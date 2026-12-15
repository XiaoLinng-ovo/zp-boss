"""Authenticated loopback API for the standalone Windows BOSS workbench."""
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
import asyncio
from contextlib import asynccontextmanager
from hmac import compare_digest
import os
from queue import Empty, Queue
from threading import Event, Lock, Thread
from typing import Literal

from fastapi import Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .browser.account_profile import PROFILE_NAME, account_key, account_lock, worker_state
from .browser.account_store import AccountStore
from .browser.cdp_runner import WindowsCdpRunner
from .browser.workbench import account_browser
from .protocol import AgentError, uuid_string
from .platform_api import PlatformSessions, PROTOCOL


CLOSE_TIMEOUT = 120


class AccountWorker:
    """Browser objects never leave their owner thread."""

    def __init__(self, browser, store, key):
        self.queue = Queue(maxsize=1)
        self.stop = Event()
        self.closing = False
        self.ready = Future()
        self.closed = Future()
        self.active = self.ready
        self.thread = Thread(target=self._run, args=(browser, store, key), daemon=True)

    def _run(self, browser, store, key):
        try:
            with browser(store, key) as bench:
                self.ready.set_result(None)
                while not self.stop.is_set() and bench.runner.is_alive():
                    try:
                        future, operation = self.queue.get_nowait()
                    except Empty:
                        if not bench.runner.wait_for_input():
                            break
                        continue
                    try:
                        future.set_result(operation(bench))
                    except Exception as error:
                        future.set_exception(error)
                    except BaseException:
                        future.set_exception(AgentError('BOSS_WORKER_INTERRUPTED'))
                        raise
        except BaseException as error:
            if not isinstance(error, Exception):
                error = AgentError('BOSS_WORKER_INTERRUPTED')
            if not self.ready.done():
                self.ready.set_exception(error)
            self.closed.set_exception(error)
        else:
            self.closed.set_result(None)
        finally:
            try:
                future, _ = self.queue.get_nowait()
            except Empty:
                pass
            else:
                future.set_exception(AgentError('BOSS_BROWSER_CLOSED'))


class Workbenches:
    def __init__(self, store, browser):
        self.store, self.browser = store, browser
        self.workers = {}
        self.lock = Lock()
        self.stopping = False

    def open(self, key):
        with self.lock:
            if self.stopping:
                raise AgentError('BOSS_SERVICE_STOPPING')
            worker = self.workers.get(key)
            if worker is None or worker.closed.done():
                # Startup still checks the OS account lease and whether the profile has live processes.
                self.store.require_enabled(key)
                worker = self.workers[key] = AccountWorker(self.browser, self.store, key)
                worker.thread.start()
            elif worker.closing:
                raise AgentError('BOSS_ACCOUNT_OPERATION_BUSY')
        worker.ready.result()
        return {'account': key, 'state': 'open'}

    def call(self, key, operation):
        with self.lock:
            worker = self.workers.get(key)
            if worker is None or worker.closed.done():
                raise AgentError('BOSS_BROWSER_CLOSED')
            if worker.closing or not worker.active.done():
                raise AgentError('BOSS_ACCOUNT_OPERATION_BUSY')
            future = worker.active = Future()

            def invoke(bench):
                try:
                    return operation(bench)
                except AgentError as error:
                    record = getattr(bench, 'record_failure', None)
                    if record is not None:
                        try:
                            record(error)
                        except Exception:
                            pass
                    raise

            worker.queue.put_nowait((future, invoke))
        return future.result()

    @staticmethod
    def _finish_close(key, worker, workers, lock):
        try:
            worker.closed.result(timeout=CLOSE_TIMEOUT)
        except FutureTimeoutError:
            raise AgentError('BOSS_ACCOUNT_CLOSE_UNAVAILABLE') from None
        with lock:
            if workers.get(key) is worker:
                del workers[key]
        return {'state': 'closed'}

    def close(self, key):
        with self.lock:
            worker = self.workers.get(key)
            if worker is None:
                return {'state': 'closed'}
            worker.closing = True
            worker.stop.set()
        return self._finish_close(key, worker, self.workers, self.lock)

    def shutdown(self):
        # Signal every worker before waiting so a long operation in one account
        # cannot prevent other accounts from receiving their stop request.
        with self.lock:
            self.stopping = True
            workers = list(self.workers.items())
            for _, worker in workers:
                worker.closing = True
                worker.stop.set()
        for key, worker in workers:
            try:
                self._finish_close(key, worker, self.workers, self.lock)
            except Exception:
                # The account lease retains its recovery evidence if shutdown failed.
                continue


class Payload(BaseModel):
    model_config = ConfigDict(extra='forbid')


class AccountInput(Payload):
    label: str | None = Field(default=None, max_length=128)


class AccountStatus(Payload):
    status: Literal['enabled', 'disabled']


class LoginEntry(Payload):
    entry: Literal['recruiter', 'general'] = 'recruiter'


class LoginMode(Payload):
    mode: Literal['qr', 'sms']


class SmsRequest(Payload):
    phone: str = Field(pattern=r'^1[3-9][0-9]{9}$')
    acceptPolicy: Literal[True]


class SmsLogin(Payload):
    code: str = Field(pattern=r'^[0-9]{6}$')


class Identity(Payload):
    recruiter: str = Field(min_length=1, max_length=128)
    company: str = Field(min_length=1, max_length=128)


class Draft(Payload):
    publicationId: str = Field(min_length=36, max_length=36)
    content: dict


class Confirmation(Payload):
    digest: str = Field(pattern=r'^[0-9a-f]{64}$')


class Inspection(Payload):
    title: str = Field(min_length=1, max_length=100)


def create_app(*, token=None, store=None, browser=account_browser, platform_only=False, capacity=2):
    token = os.environ.get('BOSS_LOCAL_API_TOKEN') if token is None else token
    if not token or not token.isascii() or len(token) < 32 or not all(33 <= ord(c) <= 126 for c in token):
        raise RuntimeError('BOSS_LOCAL_API_TOKEN must contain at least 32 printable non-space ASCII characters')
    store = AccountStore() if store is None else store
    benches = Workbenches(store, browser)
    platform = PlatformSessions(store, benches, capacity)

    def authorize(request: Request):
        # The top-level status page is read-only and contains no account or secret data.
        # Direct browser navigation has no Origin header; API routes still require Bearer auth.
        if request.method == 'GET' and request.url.path == '/' and request.headers.get('origin') is None:
            return
        header = request.headers.get('authorization', '')
        if (request.headers.get('origin') is not None or not header.isascii()
                or not compare_digest(header, 'Bearer ' + token)):
            raise AgentError('BOSS_API_UNAUTHORIZED')

    @asynccontextmanager
    async def lifespan(_):
        async def sweep():
            while True:
                await asyncio.sleep(5)
                await asyncio.to_thread(platform.sweep)

        task = asyncio.create_task(sweep()) if platform_only else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await asyncio.to_thread(benches.shutdown)

    app = FastAPI(title='Standalone BOSS', lifespan=lifespan, dependencies=[Depends(authorize)],
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'])

    @app.middleware('http')
    async def no_cache(request, call_next):
        try:
            if platform_only and request.url.path not in ('/v1/health', '/v1/rpc'):
                response = JSONResponse({'code': 'BOSS_API_NOT_FOUND'}, 404)
            else:
                response = await call_next(request)
        except Exception:
            response = JSONResponse({'code': 'BOSS_LOCAL_OPERATION_FAILED'}, 500)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_, __):
        return JSONResponse({'code': 'BOSS_API_INPUT_INVALID'}, 422)

    @app.exception_handler(AgentError)
    async def operation_error(_, error):
        code = error.code
        if code == 'BOSS_API_UNAUTHORIZED':
            status = 401
        elif code.endswith('_NOT_FOUND'):
            status = 404
        elif code.endswith('_INVALID') or code == 'BOSS_DRAFT_TOO_LARGE':
            status = 422
        elif code.endswith('_UNAVAILABLE') or code == 'BOSS_SERVICE_STOPPING':
            status = 503
        else:
            status = 409
        return JSONResponse({'code': code}, status)

    def describe(record):
        if record is None:
            raise AgentError('BOSS_ACCOUNT_NOT_FOUND')
        return dict(record.public(), worker_state=worker_state(record.key))

    def call(key, operation):
        return benches.call(account_key(key), operation)

    @app.get('/', include_in_schema=False)
    def landing():
        return HTMLResponse("""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>BOSS 独立执行服务</title><style>
body{margin:0;background:#f4f7f6;color:#172624;font:16px/1.7 "Microsoft YaHei",sans-serif}
main{max-width:680px;margin:12vh auto;padding:32px;background:#fff;border:1px solid #d7e2df;border-radius:12px;box-shadow:0 8px 28px rgba(0,40,35,.08)}
h1{margin:0 0 12px;font-size:28px}.ok{color:#006c62;font-weight:700}code{background:#eef4f2;padding:2px 6px;border-radius:4px}p{margin:10px 0}
</style><main><h1>BOSS 独立执行服务</h1>
<p><span class="ok">● 服务正在运行</span></p>
<p>这是本机 FastAPI 后端，不是业务管理后台。账号、登录、职位预填、确认发布和只读核对接口位于 <code>/v1/*</code>，均要求 Bearer 鉴权。</p>
<p>健康检查接口为 <code>GET /v1/health</code>。认证令牌不会在此页面显示。</p>
</main></html>""")

    @app.get('/v1/health')
    def health():
        return {'state': 'ready', **({**PROTOCOL, 'release': os.environ.get('BOSS_NATIVE_RELEASE')} if platform_only else {})}

    if platform_only:
        @app.post('/v1/rpc')
        async def rpc(request: Request):
            payload = bytearray()
            async for chunk in request.stream():
                if len(payload) + len(chunk) > 32 * 1024:
                    raise AgentError('BOSS_DRAFT_TOO_LARGE')
                payload.extend(chunk)
            from json import loads
            try:
                body = loads(payload)
            except (ValueError, RecursionError):
                raise AgentError('DESKTOP_INPUT_INVALID') from None
            try:
                value = await asyncio.to_thread(platform.dispatch, body)
                return {'ok': True, 'value': value}
            except AgentError as error:
                return JSONResponse({'ok': False, 'code': error.code}, status_code=409)

    @app.get('/v1/accounts')
    def accounts():
        return [describe(record) for record in store.list()]

    @app.get('/v1/accounts/{key}')
    def account(key: str):
        return describe(store.get(key))

    @app.put('/v1/accounts/{key}')
    def upsert_account(key: str, body: AccountInput):
        return describe(store.ensure(key, label=body.label))

    @app.put('/v1/accounts/{key}/status')
    def account_status(key: str, body: AccountStatus):
        if store.get(key) is None:
            raise AgentError('BOSS_ACCOUNT_NOT_FOUND')
        with account_lock(key) as directory:
            profile = directory / PROFILE_NAME
            if profile.is_dir() and WindowsCdpRunner.profile_processes(profile):
                raise AgentError('BOSS_ACCOUNT_RECOVERY_REQUIRED')
            record = store.set_status(key, body.status)
        return describe(record)

    @app.post('/v1/accounts/{key}/browser')
    def open_browser(key: str):
        return benches.open(account_key(key))

    @app.get('/v1/accounts/{key}/browser')
    def browser_status(key: str):
        return {'state': call(key, lambda bench: bench.runner.page_state())}

    @app.delete('/v1/accounts/{key}/browser')
    def close_browser(key: str):
        return benches.close(account_key(key))

    @app.post('/v1/accounts/{key}/login/open')
    def login_open(key: str, body: LoginEntry):
        return {'message': call(key, lambda bench: bench.command('login' if body.entry == 'recruiter' else 'general-login'))}

    @app.post('/v1/accounts/{key}/login/verify')
    def login_verify(key: str):
        return {'state': 'verified', 'reason': call(key, lambda bench: bench.verify(attempts=13))}

    @app.get('/v1/accounts/{key}/login/screenshot')
    def login_screenshot(key: str):
        image, _, _ = call(key, lambda bench: bench.runner.capture())
        return Response(image, media_type='image/jpeg')

    @app.post('/v1/accounts/{key}/login/mode')
    def login_mode(key: str, body: LoginMode):
        return call(key, lambda bench: bench.login_action({'kind': 'login_mode', **body.model_dump()}))

    @app.post('/v1/accounts/{key}/login/sms/request')
    def login_sms_request(key: str, body: SmsRequest):
        return call(key, lambda bench: bench.login_action({'kind': 'sms_request', **body.model_dump()}))

    @app.post('/v1/accounts/{key}/login/sms/confirm')
    def login_sms_confirm(key: str, body: SmsLogin):
        return call(key, lambda bench: bench.login_action({'kind': 'sms_login', **body.model_dump()}))

    @app.post('/v1/accounts/{key}/identity')
    def identity(key: str, body: Identity):
        if '|' in body.recruiter or '|' in body.company or not all(x.isprintable() for x in (body.recruiter, body.company)):
            raise AgentError('BOSS_BIND_INPUT_INVALID')
        return {'message': call(key, lambda bench: bench.command(f'bind {body.recruiter}|{body.company}'))}

    @app.post('/v1/accounts/{key}/publications/prepare')
    def prepare(key: str, body: Draft):
        # The caller need not manage BOSS work addresses. An empty location leaves
        # the existing platform value untouched and still requires form readback.
        content = {'location': '', **body.content}
        return call(key, lambda bench: bench.prepare(content, body.publicationId))

    @app.post('/v1/accounts/{key}/publications/{publication_id}/confirm')
    def submit(key: str, publication_id: str, body: Confirmation):
        account_key(key)
        uuid_string(publication_id)
        return store.publication(key, publication_id) or call(key, lambda bench: bench.submit(publication_id, body.digest))

    @app.get('/v1/accounts/{key}/publications/{publication_id}')
    def publication(key: str, publication_id: str):
        account_key(key)
        uuid_string(publication_id)
        recorded = store.publication(key, publication_id)
        if recorded is not None:
            return recorded
        try:
            return call(key, lambda bench: bench.publication(publication_id))
        except AgentError as error:
            if error.code == 'BOSS_BROWSER_CLOSED':
                raise AgentError('BOSS_PUBLICATION_NOT_FOUND') from None
            raise

    @app.post('/v1/accounts/{key}/publications/cancel')
    def cancel(key: str):
        return call(key, lambda bench: bench.command('cancel'))

    @app.post('/v1/accounts/{key}/jobs/inspect')
    def inspect(key: str, body: Inspection):
        return call(key, lambda bench: bench.inspect(body.title))

    @app.post('/v1/accounts/{key}/jobs/list')
    def list_jobs(key: str):
        return call(key, lambda bench: bench.list_jobs())

    return app


def _preflight_browser_runtime():
    try:
        import psutil  # noqa: F401
        import websockets  # noqa: F401
    except ImportError as error:
        raise RuntimeError('Install the Windows browser dependencies before starting the API') from error
    from .browser.native_login import installed_chrome
    installed_chrome()


def main():
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description='Standalone BOSS loopback API')
    parser.add_argument('--port', type=int, default=8410)
    parser.add_argument('--platform-only', action='store_true')
    parser.add_argument('--capacity', type=int, choices=range(1, 9), default=2)
    args = parser.parse_args()
    # /v1/health must not report ready when browser operations cannot start.
    _preflight_browser_runtime()
    uvicorn.run(create_app(platform_only=args.platform_only, capacity=args.capacity), host='127.0.0.1',
                port=args.port, access_log=False, proxy_headers=False)


if __name__ == '__main__':
    main()
