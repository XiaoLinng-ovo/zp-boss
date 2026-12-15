"""Private BOSS executor contract for the main site's database-fenced sessions."""
from dataclasses import dataclass, field
from hashlib import sha256
import json
from threading import Lock
import time

from .protocol import AgentError, action, binding, exact, uuid_string
from .session import DesktopSession, Purpose

PROTOCOL = {'service': 'smartrecruit-boss-native', 'protocol': 1, 'publicationProtocol': 1}
PREFIX = 'platform-'


def account_for(assigned):
    scope = [assigned[key] for key in ('organizationId', 'ownerUserId', 'provider', 'connectionId')]
    return PREFIX + sha256(json.dumps(scope, separators=(',', ':')).encode()).hexdigest()[:48]


@dataclass
class Entry:
    assigned: dict
    account: str
    expires: float
    lock: Lock = field(default_factory=Lock)
    session: DesktopSession | None = None
    opened: bool = False
    revoked: bool = False
    stopped: dict | None = None
    stopped_at: float = 0


class PlatformSessions:
    def __init__(self, store, benches, capacity):
        self.store, self.benches, self.capacity = store, benches, capacity
        self.lock = Lock()
        self.entries = {}

    def dispatch(self, body):
        exact(body, ('method', 'binding', 'data'))
        assigned = binding(body['binding'])
        sid, method, data = assigned['sessionId'], body['method'], body['data']
        account = account_for(assigned)
        with self.lock:
            entry = self.entries.get(sid)
            if method == 'init':
                exact(data, ('expiresAt', 'accountRef'))
                until = data['expiresAt']
                if type(until) is not int or not 0 < until / 1000 - time.time() <= 605:
                    raise AgentError('DESKTOP_SESSION_INACTIVE')
                if data['accountRef'] not in (None, account):
                    raise AgentError('DESKTOP_INPUT_INVALID')
                live = [item for item in self.entries.values() if item.stopped is None]
                if entry or len(live) >= self.capacity or any(item.account == account for item in live):
                    raise AgentError('BOSS_ACCOUNT_OPERATION_BUSY')
                entry = self.entries[sid] = Entry(assigned, account, until / 1000)
            if not entry or entry.assigned != assigned:
                raise AgentError('DESKTOP_SESSION_NOT_FOUND')
            if not entry.lock.acquire(blocking=False):
                if method == 'release':
                    entry.revoked = True
                raise AgentError('BOSS_ACCOUNT_OPERATION_BUSY')
        try:
            return self._dispatch(entry, method, data)
        finally:
            entry.lock.release()

    def _dispatch(self, entry, method, data):
        if method == 'init':
            self.store.ensure(entry.account)
            entry.opened = True  # A failed start can leave browser processes behind.
            self.benches.open(entry.account)

            def initialize(bench):
                session = DesktopSession(entry.assigned, bench.runner, purpose=Purpose.LOGIN, owns_backend=False)
                session.expires = session.clock() + max(0, entry.expires - time.time())
                entry.session = session
                bench.runner.open_recruiter()

            self.benches.call(entry.account, initialize)
            return {'guidedLoginProtocol': 1, 'smsLoginProtocol': 1, 'publicationProtocol': 1}
        if method in ('stop', 'release'):
            exact(data, ('capture',) if method == 'stop' else ())
            capture = data.get('capture', False)
            if type(capture) is not bool:
                raise AgentError('DESKTOP_INPUT_INVALID')
            return self.stop(entry, capture)
        if entry.stopped is not None or entry.revoked or time.time() >= entry.expires or not entry.session:
            raise AgentError('DESKTOP_SESSION_INACTIVE')
        return self.benches.call(entry.account, lambda bench: self.operate(entry, bench, method, data))

    @staticmethod
    def operate(entry, bench, method, data):
        session = entry.session
        if session.expire():
            raise AgentError('DESKTOP_SESSION_INACTIVE')
        request = {'id': 1, 'binding': session.binding, 'method': method}
        if method == 'view':
            exact(data, ())
            try:
                result = session.handle(request)
            except AgentError as error:
                if error.code in ('BOSS_PAGE_BLANK', 'BOSS_PAGE_NOT_READY'):
                    return {'state': 'page_unavailable', 'pageIssue': 'returned_to_blank'}
                if error.code == 'DESKTOP_LOGIN_INPUT_FORBIDDEN':
                    # No dashboard or recruiter data is sent as a login screenshot.
                    if bench.runner.page_state() == 'trusted':
                        return {'state': 'verification_pending'}
                raise
            return {'state': 'waiting_login', 'frame': result['frame']}
        if method == 'act':
            exact(data, ('action',))
            parsed = action(data['action'])
            if parsed['kind'] == 'verify_login':
                try:
                    result = session.verify_login()
                    return result
                except AgentError as error:
                    if error.code != 'DESKTOP_LOGIN_NOT_VERIFIED':
                        raise
                    return {'loginFeedback': {'state': 'needs_attention', 'reason': '尚未核验 BOSS 登录，请确认平台页面后重试'}}
            if parsed['kind'] == 'refresh' and not session.frame:
                bench.cancel_publication()
                bench.runner.open_recruiter()
                return {}
            if not session.frame:
                raise AgentError('DESKTOP_FRAME_NOT_READY')
            bench.cancel_publication()
            return session.handle(dict(request, action=parsed, sequence=session.sequence, frameId=session.frame[0]))
        if method == 'publication':
            exact(data, ('command',))
            command = data['command']
            kind = command.get('kind') if isinstance(command, dict) else None
            if kind == 'prepare':
                exact(command, ('kind', 'publicationId', 'content'))
                bench.verify()
                return bench.prepare(command['content'], uuid_string(command['publicationId']), verified=True,
                                     distinct_execution=True, deadline=session.expires)
            if kind == 'submit':
                exact(command, ('kind', 'publicationId', 'digest'))
                return bench.submit(uuid_string(command['publicationId']), command['digest'],
                                    permitted=lambda: not entry.revoked and session.permitted())
            if kind == 'inspect':
                exact(command, ('kind', 'title', 'publicationId'))
                uuid_string(command['publicationId'])
                try:
                    return bench.inspect(command['title'], require_identity=False)
                except AgentError as error:
                    if error.code != 'DESKTOP_LOGIN_NOT_VERIFIED':
                        raise
                    return {'state': 'login_required', 'conclusion': 'unknown', 'title': command['title'],
                            'reason': '请先在本机 BOSS 窗口登录，再核对发布结果。', 'evidence': []}
        raise AgentError('DESKTOP_METHOD_UNSUPPORTED')

    def stop(self, entry, capture):
        if entry.stopped is not None:
            return entry.stopped
        verified_runner = None
        if capture:
            if entry.revoked or not entry.session or not entry.session.login_verified or time.time() >= entry.expires:
                raise AgentError('DESKTOP_LOGIN_NOT_VERIFIED')

            def verify_shutdown(bench):
                entry.session.verify_login()
                entry.session.close()
                return bench.runner

            verified_runner = self.benches.call(entry.account, verify_shutdown)
        elif entry.session and entry.session.permitted():
            # Worker cleanup still owns browser termination even if the page is gone.
            try:
                self.benches.call(entry.account, lambda _: entry.session.close())
            except AgentError as error:
                if error.code != 'BOSS_BROWSER_CLOSED':
                    raise
        if entry.opened:
            self.benches.close(entry.account)
        result = {'closed': True}
        if verified_runner is not None and verified_runner.profile_ready:
            result['accountRef'] = entry.account
        with self.lock:
            entry.stopped, entry.stopped_at = result, time.time()
        return result

    def sweep(self):
        now = time.time()
        with self.lock:
            candidates = []
            for sid, entry in list(self.entries.items()):
                if entry.stopped_at and now >= max(entry.expires, entry.stopped_at) + 120:
                    del self.entries[sid]
                elif entry.stopped is None and (entry.revoked or now >= entry.expires):
                    candidates.append(entry)
        for entry in candidates:
            if not entry.lock.acquire(blocking=False):
                continue
            try:
                if entry.opened:
                    self.benches.close(entry.account)
                with self.lock:
                    entry.stopped = {'closed': True}
                    entry.stopped_at = time.time()
            except Exception:
                # Keep ambiguous shutdowns fenced; never recycle the account/slot.
                pass
            finally:
                entry.lock.release()
