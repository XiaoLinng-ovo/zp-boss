"""Interactive owner of one persistent account browser."""
from contextlib import contextmanager
from functools import wraps
import json
from pathlib import Path
from queue import Empty, SimpleQueue
import sys
from threading import Thread
import time
from uuid import uuid4

from ..profile import export_profile
from ..protocol import AgentError, action, uuid_string
from ..publication import digest
from ..session import DesktopSession, Purpose
from .account_profile import account_profile
from .account_store import AccountStore
from .local_profile import save_archive
from .cdp_runner import WindowsCdpRunner


def _records_errors(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except AgentError as error:
            self.record_failure(error)
            raise
    return wrapped


class Workbench:
    def __init__(self, runner, *, record_result=None, store=None, account=None):
        self.runner = runner
        self.record_result = record_result
        self.backup_requested = False
        self.identity = None
        self.store, self.account = store, account
        self.pending_session = self.pending_id = self.pending_content = self.pending_result = None
        self.sms = None
        self.assignment = {k: str(uuid4()) for k in ('organizationId', 'ownerUserId', 'connectionId')}

    def record_failure(self, error):
        if self.record_result is None or getattr(error, '_account_recorded', False):
            return
        self.record_result(ok=False, error=error.code)
        try:
            error._account_recorded = True
        except Exception:
            pass

    def record_code(self, code):
        if self.record_result is not None:
            self.record_result(ok=False, error=code)

    def track(self, operation, *, verifies=False):
        try:
            result = operation()
        except AgentError as error:
            self.identity = None
            self.cancel_publication()
            self.record_failure(error)
            raise
        if verifies and self.record_result is not None:
            self.record_result(ok=True)
        return result

    def verify(self, *, attempts=1):
        def check():
            for attempt in range(attempts):
                try:
                    return self.runner.verify_login()['loginFeedback']['reason']
                except AgentError as error:
                    if error.code != 'DESKTOP_LOGIN_NOT_VERIFIED' or attempt == attempts - 1:
                        raise
                    self.runner.page.wait_for_timeout(500)

        return self.track(check, verifies=True)

    @_records_errors
    def command(self, line):
        name, _, argument = line.strip().partition(' ')
        argument = argument.strip()
        if name in ('login', 'recruiter', 'general-login') and not argument:
            self.cancel_publication()
            self.identity = None
            state = self.track(lambda: self.runner.open_login_entry(recruiter=name != 'general-login'))
            if state == 'authenticated':
                return '当前已显示 BOSS 招聘端，无需重新扫码。可输入 verify 核验。'
            if state == 'needs_attention':
                return 'BOSS 需要人工处理。请在当前窗口按平台提示操作，然后核验登录。'
            if getattr(self.runner, '_lazy', False) is True:
                return 'BOSS 登录页已打开。请在独立浏览器完成登录，然后输入 verify 核验。'
            return '登录控件已稳定显示。请在独立浏览器完成登录，然后输入 verify 核验。'
        if name == 'status' and not argument:
            return self.runner.page_state()
        if name == 'verify' and not argument:
            return self.verify()
        if name == 'bind':
            self.cancel_publication()
            recruiter, separator, company = (v.strip() for v in argument.partition('|'))
            if not separator or '|' in company or any(not v or len(v) > 128 or any(ord(c) < 32 for c in v)
                                                      for v in (recruiter, company)):
                raise AgentError('BOSS_BIND_INPUT_INVALID')
            self.identity = None
            self.verify()
            self.identity = {'招聘者': recruiter, '公司名称': company}
            return '已记录本次人工核对。职位预填会先回读招聘者及公司；这不是平台身份绑定。'
        if name == 'screenshot' and not argument:
            image, _, _ = self.runner.capture()
            path = self.runner.profile.parent / f'login-{uuid4().hex}.jpg'
            with path.open('xb') as output:
                output.write(image)
            return f'登录截图：{path}（可能包含有效二维码，不要分享）'
        if name == 'jobs' and not argument:
            return self.list_jobs()
        if name in ('prepare', 'inspect') and argument:
            return self.job(name, argument)
        if name == 'submit':
            publication_id, separator, proof = argument.partition(' ')
            if not separator:
                raise AgentError('BOSS_COMMAND_INVALID')
            return self.submit(publication_id, proof.strip())
        if name == 'publication' and argument:
            return self.publication(argument)
        if name == 'cancel' and not argument:
            self.cancel_publication()
            return {'state': 'cancelled'}
        raise AgentError('BOSS_COMMAND_INVALID')

    def require_confirmed_login(self):
        self.verify()
        if self.identity is None:
            raise AgentError('BOSS_ACCOUNT_CONFIRMATION_REQUIRED')

    def job(self, name, argument):
        if name == 'prepare':
            self.require_confirmed_login()
            with Path(argument.strip('"')).open('rb') as source:
                data = source.read(65537)
            if len(data) > 65536:
                raise AgentError('BOSS_DRAFT_TOO_LARGE')
            return self.prepare(json.loads(data.decode('utf-8-sig')), str(uuid4()), verified=True)
        return self.inspect(argument)

    @_records_errors
    def list_jobs(self):
        self.require_confirmed_login()
        self.cancel_publication()
        with self.runner.operation(Purpose.INSPECTION):
            self.runner.open_job_management()
            return {'state': 'ready', 'scope': 'visible_page', **self.runner.read_job_rows_stable()}

    @_records_errors
    def inspect(self, title, *, require_identity=True):
        if require_identity:
            self.require_confirmed_login()
        else:
            self.verify()
        self.cancel_publication()
        command = {'kind': 'inspect', 'title': title}
        purpose = Purpose.INSPECTION
        assigned = dict(self.assignment, sessionId=str(uuid4()), provider='boss', generation=1)
        with self.runner.operation(purpose):
            session = DesktopSession(assigned, self.runner, purpose=purpose, owns_backend=False)
            try:
                result = session.handle({'id': 1, 'method': 'publication', 'binding': assigned, 'command': command})
                return result
            finally:
                session.close()

    def cancel_publication(self):
        if self.pending_session is not None:
            self.pending_session.close()
        self.pending_session = self.pending_id = self.pending_content = self.pending_result = None

    @_records_errors
    def publication(self, publication_id):
        uuid_string(publication_id)
        self.expire_confirmation()
        if self.store is not None:
            recorded = self.store.publication(self.account, publication_id)
            if recorded is not None:
                return recorded
        if self.pending_id == publication_id:
            return dict(self.pending_result, publicationId=publication_id)
        raise AgentError('BOSS_PUBLICATION_NOT_FOUND')

    def expire_confirmation(self):
        if self.pending_session is not None:
            pending = self.pending_session.publication.pending
            if pending is None or time.monotonic() >= pending[2]:
                self.cancel_publication()

    @_records_errors
    def prepare(self, content, publication_id, *, verified=False, distinct_execution=False, deadline=None):
        uuid_string(publication_id)
        self.expire_confirmation()
        if not isinstance(content, dict):
            raise AgentError('PUBLICATION_CONTENT_INVALID')
        content_digest = digest({'content': content, 'execution': publication_id}) if distinct_execution else digest({'details': {}, **content})
        if self.store is not None:
            recorded = self.store.publication(self.account, publication_id, fingerprint=content_digest)
            if recorded is not None:
                return recorded
        if self.pending_id == publication_id:
            if self.pending_content != content_digest:
                raise AgentError('BOSS_PUBLICATION_ID_CONFLICT')
            return dict(self.pending_result, publicationId=publication_id)
        if not verified:
            self.require_confirmed_login()
        self.cancel_publication()
        assigned = dict(self.assignment, sessionId=str(uuid4()), provider='boss', generation=1)
        with self.runner.operation(Purpose.PUBLICATION):
            session = DesktopSession(assigned, self.runner, purpose=Purpose.PUBLICATION, owns_backend=False,
                                     expected_identity=self.identity)
            if deadline is not None:
                session.expires = min(session.expires, deadline)
            try:
                result = session.handle({'id': 1, 'method': 'publication', 'binding': assigned,
                                         'command': {'kind': 'prepare', 'content': content}})
            except BaseException:
                session.close()
                raise
        if result.get('state') == 'awaiting_confirmation':
            self.pending_session, self.pending_id = session, publication_id
            self.pending_content, self.pending_result = content_digest, result
        else:
            session.close()
            if result.get('state') == 'needs_attention':
                self.record_code('BOSS_PUBLICATION_NEEDS_ATTENTION')
        return dict(result, publicationId=publication_id)

    @_records_errors
    def submit(self, publication_id, proof, *, permitted=lambda: True):
        uuid_string(publication_id)
        if self.store is None:
            raise AgentError('BOSS_PUBLICATION_STORE_REQUIRED')
        recorded = self.store.publication(self.account, publication_id)
        if recorded is not None:
            return recorded
        self.expire_confirmation()
        # The prepared form may not display the recruiter dashboard. Submit
        # still checks the platform identity and every field on that same form.
        if self.pending_session is None or self.pending_id != publication_id:
            raise AgentError('PUBLICATION_CONFIRMATION_STALE')
        session = self.pending_session
        reserved = False

        def reserve():
            nonlocal reserved
            if not permitted() or not session.permitted():
                raise AgentError('DESKTOP_SESSION_INACTIVE')
            self.store.reserve_publication(self.account, publication_id, self.pending_content)
            reserved = True

        session.before_publication_click = reserve
        try:
            with self.runner.operation(Purpose.PUBLICATION):
                result = session.handle({'id': 1, 'method': 'publication', 'binding': session.binding,
                                         'command': {'kind': 'submit', 'digest': proof}})
            if reserved:
                self.store.finish_publication(self.account, publication_id, result['state'])
            if result.get('state') == 'needs_attention':
                self.record_code('BOSS_PUBLICATION_NEEDS_ATTENTION')
            elif result.get('state') == 'unknown':
                self.record_code('BOSS_PUBLICATION_UNKNOWN')
            return dict(result, publicationId=publication_id)
        finally:
            self.cancel_publication()

    @_records_errors
    def login_action(self, command):
        from ..sms_login import BossSmsLogin
        parsed = action(command)
        if parsed['kind'] not in ('login_mode', 'sms_request', 'sms_login', 'verify_login'):
            raise AgentError('DESKTOP_INPUT_INVALID')
        if parsed['kind'] == 'verify_login':
            return {'state': 'verified', 'reason': self.verify()}
        self.cancel_publication()
        self.identity = None
        if self.sms is None:
            self.sms = BossSmsLogin(self.runner.login_surface(), self.runner.is_alive, self.runner.paste_text)
        if parsed['kind'] == 'login_mode':
            return self.sms.guided(parsed)
        return {'smsFeedback': self.sms.execute(parsed)}


def _receive(lines):
    try:
        for line in sys.stdin:
            lines.put(line.strip())
    finally:
        lines.put(None)


def _report(error):
    print(error.code if isinstance(error, AgentError) else 'BOSS_LOCAL_INPUT_FAILED', flush=True)
    if isinstance(error, AgentError) and error.code == 'BOSS_ACCOUNT_IN_USE':
        print('该账号的浏览器已在使用，请直接操作原窗口。', flush=True)
    if isinstance(error, AgentError) and error.code == 'BOSS_PAGE_BLANK':
        print('BOSS 页面为空；未核验、截图或操作职位。可在同一窗口重试 login。', flush=True)
    if isinstance(error, AgentError) and error.code == 'BOSS_PAGE_NOT_READY':
        print('当前是本机状态页，不是 BOSS 登录页。请打开登录入口后再试。', flush=True)
    if isinstance(error, AgentError) and error.code == 'BOSS_LOGIN_ENTRY_NOT_READY':
        print('BOSS 未能持续显示可用登录控件，先不要扫码。浏览器和账号环境已保留。', flush=True)


@contextmanager
def account_browser(store, key, *, recover=False):
    with account_profile(key, recover=recover, authorize=store.require_enabled) as lease:
        def record(**result):
            store.mark_result(key, **result)

        try:
            runner = WindowsCdpRunner.start_account(lease)
        except AgentError as error:
            record(ok=False, error=error.code)
            raise
        workbench = Workbench(runner, record_result=record, store=store, account=key)
        try:
            store.mark_used(key)
            yield workbench
        finally:
            workbench.cancel_publication()
            try:
                if not runner.close():
                    raise AgentError('BOSS_ACCOUNT_RECOVERY_REQUIRED')
                lease.confirm_stopped()
            except AgentError as error:
                record(ok=False, error=error.code)
                raise
        if workbench.backup_requested:
            _backup(runner)


def serve(key, *, recover=False, open_login=False, recruiter_entry=True):
    if not sys.stdin.isatty():
        raise AgentError('BOSS_INTERACTIVE_TERMINAL_REQUIRED')
    store = AccountStore()
    with account_browser(store, key, recover=recover) as workbench:
        runner = workbench.runner
        if open_login:
            try:
                print(workbench.command('login' if recruiter_entry else 'general-login'), flush=True)
            except AgentError as error:
                _report(error)
        state = runner.page_state()
        print(f'账号环境：{key}；当前页面：{state}', flush=True)
        if state in ('page_blank', 'page_waiting', 'page_retry') and not open_login:
            print('输入 login 打开 BOSS 登录入口，或在已打开的招聘页运行 verify。', flush=True)
        print('命令：status / login / general-login / verify / bind 招聘者|公司 / screenshot / jobs / prepare JSON路径 / submit 发布ID 确认摘要 / publication 发布ID / cancel / inspect 职位名称 / backup-and-exit / exit', flush=True)
        lines = SimpleQueue()
        Thread(target=_receive, args=(lines,), daemon=True).start()
        previous_state = state
        while runner.is_alive():
            try:
                line = lines.get_nowait()
            except Empty:
                if not runner.wait_for_input():
                    break
                state = runner.page_state()
                if state != previous_state and state in ('page_blank', 'page_retry', 'page_untrusted'):
                    workbench.identity = None
                    workbench.cancel_publication()
                    error = AgentError('BOSS_PAGE_UNTRUSTED' if state == 'page_untrusted' else 'BOSS_PAGE_BLANK')
                    workbench.record_result(ok=False, error=error.code)
                    _report(error)
                previous_state = state
                continue
            if line is None or line == 'exit':
                break
            if not line:
                continue
            try:
                if line == 'backup-and-exit':
                    workbench.require_confirmed_login()
                    workbench.backup_requested = True
                    break
                result = workbench.command(line)
                print(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, indent=2), flush=True)
            except (AgentError, OSError, ValueError) as error:
                _report(error)


def _backup(runner):
    if not runner.profile_ready:
        raise AgentError('DESKTOP_PROFILE_SHUTDOWN_UNCLEAN')
    target = runner.profile.parent / f'backup-{uuid4().hex}.dpapi'
    save_archive(export_profile(runner.profile), target=target)
    print(f'备份已按当前 Windows 用户加密：{target}', flush=True)
