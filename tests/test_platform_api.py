from contextlib import contextmanager
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from uuid import uuid4

try:
    from fastapi.testclient import TestClient
    from boss_service.local_api import create_app
except ModuleNotFoundError as error:
    if error.name not in ('fastapi', 'httpx'):
        raise
    raise unittest.SkipTest('Install the API and test dependencies') from None

from boss_service.browser.account_store import AccountStore
from boss_service.platform_api import account_for
from boss_service.protocol import AgentError


class NativeApiTests(unittest.TestCase):
    def setUp(self):
        self.store = AccountStore(self.enterContext(TemporaryDirectory()))
        self.started, self.closed = [], []
        self.unclean = False
        self.authenticated = False
        self.binding = {key: str(uuid4()) for key in ('organizationId', 'ownerUserId', 'connectionId', 'sessionId')}
        self.binding.update(provider='boss', generation=2)
        token = 'native-test-token-' * 3
        app = create_app(token=token, store=self.store, browser=self.browser, platform_only=True)
        self.client = self.enterContext(TestClient(app, base_url='http://127.0.0.1', headers={'Authorization': 'Bearer ' + token}))

    @contextmanager
    def browser(self, store, key):
        test = self
        self.started.append(key)

        class Browser:
            runner = None
            profile_ready = False

            def is_alive(self):
                return True

            def wait_for_input(self):
                Event().wait(.01)
                return True

            def open_recruiter(self):
                pass

            def page_state(self):
                return 'trusted'

            def capture(self):
                if test.authenticated:
                    raise AgentError('DESKTOP_LOGIN_INPUT_FORBIDDEN')
                return bytes.fromhex('ffd8ffd9'), 1280, 800

            def verify_login(self):
                if not test.authenticated:
                    raise AgentError('DESKTOP_LOGIN_NOT_VERIFIED')
                return {'loginFeedback': {'state': 'ready', 'stage': 'authenticated', 'reason': 'Verified'}, 'loginVerified': True}

        browser = Browser()
        browser.runner = browser
        yield browser
        if self.unclean:
            raise AgentError('BOSS_ACCOUNT_RECOVERY_REQUIRED')
        browser.profile_ready = True
        self.closed.append(key)

    def rpc(self, method, data=None, scope=None):
        return self.client.post('/v1/rpc', json={'method': method, 'binding': scope or self.binding, 'data': data or {}})

    def initialize(self, scope=None, *, expires=60, ref=None):
        return self.rpc('init', {'expiresAt': int((time.time() + expires) * 1000), 'accountRef': ref}, scope)

    def test_scope_fencing_and_verified_close_without_screenshot(self):
        account = account_for(self.binding)
        self.assertEqual(self.client.get('/v1/health').json()['service'], 'smartrecruit-boss-native')
        self.assertEqual(self.client.get('/v1/accounts').status_code, 404)
        self.assertEqual(self.initialize(ref='platform-other').status_code, 409)
        self.assertEqual(self.initialize(expires=-1).status_code, 409)
        self.assertEqual(self.initialize().status_code, 200)
        self.assertEqual(self.initialize().status_code, 409)
        self.assertEqual(self.initialize(dict(self.binding, sessionId=str(uuid4()))).status_code, 409)
        self.assertEqual(self.rpc('view', scope=dict(self.binding, generation=3)).status_code, 409)
        self.assertEqual(self.rpc('view', scope=dict(self.binding, ownerUserId=str(uuid4()))).status_code, 409)
        self.assertEqual(self.rpc('view').json()['value']['state'], 'waiting_login')
        self.assertEqual(self.rpc('stop', {'capture': True}).status_code, 409)
        self.authenticated = True
        self.assertEqual(self.rpc('view').json()['value'], {'state': 'verification_pending'})
        self.assertTrue(self.rpc('act', {'action': {'kind': 'verify_login'}}).json()['value']['loginVerified'])
        for _ in range(2):
            self.assertEqual(self.rpc('stop', {'capture': True}).json()['value'], {'closed': True, 'accountRef': account})
        self.assertEqual(self.closed, [account])

    def test_unconfirmed_close_cannot_recycle_capacity_or_claim_success(self):
        self.assertEqual(self.initialize().status_code, 200)
        self.unclean = True
        for _ in range(2):
            self.assertEqual(self.rpc('stop', {'capture': False}).json()['code'], 'BOSS_ACCOUNT_RECOVERY_REQUIRED')
        self.assertEqual(self.initialize(dict(self.binding, sessionId=str(uuid4()))).status_code, 409)
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.closed, [])
