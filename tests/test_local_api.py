from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import unittest
from unittest.mock import patch
from uuid import uuid4

try:
    from fastapi.testclient import TestClient
    from boss_service.local_api import create_app
except ModuleNotFoundError as error:
    if error.name not in ('fastapi', 'httpx'):
        raise
    raise unittest.SkipTest('Install the optional api and test dependencies') from None

from boss_service.browser.account_store import AccountStore
from boss_service.browser.account_profile import account_profile
from boss_service.browser.cdp_runner import WindowsCdpRunner
from boss_service.browser.workbench import Workbench
import boss_service.local_api as local_api
from boss_service.protocol import AgentError
from test_publication import content


class LocalApiTests(unittest.TestCase):
    def setUp(self):
        self.store = AccountStore(self.enterContext(TemporaryDirectory()))
        self.started, self.stopped, self.failures = [], [], []
        self.entered, self.release = Event(), Event()
        self.addCleanup(self.release.set)
        token = 'local-test-token-' * 3
        app = create_app(token=token, store=self.store, browser=self.browser)
        self.client = self.enterContext(TestClient(app, base_url='http://127.0.0.1',
                                                   headers={'Authorization': 'Bearer ' + token}))

    @contextmanager
    def browser(self, store, key):
        test = self
        owner = get_ident()
        self.started.append(key)

        class Bench:
            def __init__(self):
                self.runner = self

            def is_alive(self):
                test.assertEqual(get_ident(), owner)
                return True

            def wait_for_input(self):
                test.assertEqual(get_ident(), owner)
                Event().wait(.01)
                return True

            def page_state(self):
                test.assertEqual(get_ident(), owner)
                return 'page_blank'

            def record_failure(self, error):
                test.assertEqual(get_ident(), owner)
                test.failures.append(error.code)

            def verify(self, *, attempts):
                test.assertEqual(get_ident(), owner)
                if key == 'alice':
                    test.entered.set()
                    if not test.release.wait(5):
                        raise AgentError('TEST_DEADLINE')
                raise AgentError('DESKTOP_LOGIN_NOT_VERIFIED')

        try:
            yield Bench()
        finally:
            self.stopped.append(key)

    def test_authentication_and_validation_do_not_echo_secrets(self):
        self.assertEqual(self.client.get('/v1/health', headers={'Authorization': ''}).status_code, 401)
        self.assertEqual(self.client.get('/v1/health', headers={'Origin': 'http://localhost'}).status_code, 401)
        self.assertEqual(self.client.get('/v1/health', headers={'Host': 'example.org'}).status_code, 400)
        self.assertEqual(self.client.get('/v1/health').headers['cache-control'], 'no-store')
        landing = self.client.get('/', headers={'Authorization': ''})
        self.assertEqual(landing.status_code, 200)
        self.assertIn('BOSS 独立执行服务', landing.text)
        self.assertNotIn('local-test-token', landing.text)
        self.assertEqual(landing.headers['cache-control'], 'no-store')
        self.assertEqual(self.client.get('/', headers={'Origin': 'http://localhost'}).status_code, 401)
        response = self.client.post('/v1/accounts/alice/login/sms/confirm', json={'code': 'private-invalid'})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json(), {'code': 'BOSS_API_INPUT_INVALID'})

    def test_account_worker_reused_and_other_accounts_not_blocked(self):
        alice = '/v1/accounts/alice'
        bob = '/v1/accounts/bob'
        for base in (alice, alice, bob):
            self.assertEqual(self.client.post(base + '/browser').status_code, 200)
        self.assertEqual(self.started, ['alice', 'bob'])
        self.assertEqual(self.client.get(alice + '/browser').json(), {'state': 'page_blank'})
        with ThreadPoolExecutor(max_workers=1) as pool:
            response = pool.submit(self.client.post, alice + '/login/verify')
            try:
                self.assertTrue(self.entered.wait(5))
                self.assertEqual(self.client.get(alice + '/browser').json(), {'code': 'BOSS_ACCOUNT_OPERATION_BUSY'})
                self.assertEqual(self.client.get(bob + '/browser').json(), {'state': 'page_blank'})
            finally:
                self.release.set()
            self.assertEqual(response.result(timeout=5).json(), {'code': 'DESKTOP_LOGIN_NOT_VERIFIED'})
            self.assertEqual(self.failures, ['DESKTOP_LOGIN_NOT_VERIFIED'])
        self.assertEqual(self.client.delete(alice + '/browser').json(), {'state': 'closed'})
        self.assertEqual(self.stopped, ['alice'])
        self.assertEqual(self.client.post(alice + '/browser').status_code, 200)
        self.assertEqual(self.started, ['alice', 'bob', 'alice'])

    def test_disabled_account_and_orphaned_publication_without_browser(self):
        self.store.ensure('alice')
        self.store.set_status('alice', 'disabled')
        self.assertEqual(self.client.post('/v1/accounts/alice/browser').json(), {'code': 'BOSS_ACCOUNT_DISABLED'})
        identifier = str(uuid4())
        self.store.reserve_publication('alice', identifier, 'example')
        route = '/v1/accounts/alice/publications/' + identifier
        self.assertEqual(self.client.get(route).json()['state'], 'unknown')
        self.assertEqual(self.client.post(route + '/confirm', json={'digest': '0' * 64}).json()['state'], 'unknown')
        self.assertEqual(self.client.get('/v1/accounts/bob/publications/' + identifier).status_code, 404)
        self.assertFalse(self.started)


class WorkbenchesCloseTests(unittest.TestCase):
    def test_close_timeout_returns_named_error_and_keeps_worker_fenced(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        store = AccountStore(root)
        release = Event()

        @contextmanager
        def browser(_, __):
            class Runner:
                def is_alive(self):
                    return True

                def wait_for_input(self):
                    release.wait(1)
                    return True

            class Bench:
                runner = Runner()

            yield Bench()

        benches = local_api.Workbenches(store, browser)
        benches.open('alice')
        with patch.object(local_api, 'CLOSE_TIMEOUT', 0.02):
            with self.assertRaisesRegex(AgentError, 'BOSS_ACCOUNT_CLOSE_UNAVAILABLE'):
                benches.close('alice')
        self.assertIn('alice', benches.workers)
        release.set()
        self.assertEqual(benches.close('alice'), {'state': 'closed'})
        self.assertNotIn('alice', benches.workers)


@unittest.skipUnless(os.name == 'nt' and os.environ.get('BOSS_WINDOWS_BROWSER_TESTS') == '1',
                     'Set BOSS_WINDOWS_BROWSER_TESTS=1 with Windows dependencies installed')
class LocalApiCdpPublicationTests(unittest.TestCase):
    def test_authenticated_current_page_list_waits_for_trusted_iframe_and_returns_visible_rows(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch('boss_service.browser.paths.local_data_root', return_value=root))
        store = AccountStore(root)
        fixture = root / 'recruiter-list.html'
        fixture.write_text('''<!doctype html><meta charset="utf-8"><div id="app"></div><script>
if (location.pathname === '/web/chat/job/list') {
  app.innerHTML = '<div role="progressbar">正在加载</div>';
  setTimeout(() => { app.innerHTML = `
    <div class="total-num">共 1 个职位</div>
    <article data-job-id="demo"><a data-job-title>离线招聘专员</a><span data-job-status>开放中</span></article>
    <article data-job-id="hidden" hidden><a data-job-title>隐藏职位</a></article>`;
  }, 550);
} else {
  app.innerHTML = '<nav><button>职位管理</button><a>沟通</a></nav>';
  app.querySelector('button').onclick = () => setTimeout(() => {
    const frame = document.createElement('iframe');
    frame.src = '/web/chat/job/list?private-fixture-value=1';
    app.append(frame);
  }, 300);
}
</script>''', encoding='utf-8')

        @contextmanager
        def browser(store, key):
            with account_profile(key) as lease:
                runner = WindowsCdpRunner.start_fixture(fixture, account_path=lease.profile)
                try:
                    yield Workbench(runner, account=key, store=store)
                finally:
                    self.assertTrue(runner.close())
                    lease.confirm_stopped()

        token = 'local-browser-test-token-' * 3
        app = create_app(token=token, store=store, browser=browser)
        base = '/v1/accounts/fixture-list'
        with TestClient(app, base_url='http://127.0.0.1',
                        headers={'Authorization': 'Bearer ' + token}) as client:
            self.assertEqual(client.post(base + '/browser').status_code, 200)
            self.assertEqual(client.get(base + '/browser').json(), {'state': 'page_waiting'})
            self.assertEqual(client.post(base + '/jobs/list').json(), {'code': 'BOSS_PAGE_NOT_READY'})
            self.assertEqual(client.post(base + '/login/open', json={'entry': 'recruiter'}).status_code, 200)
            self.assertEqual(client.post(base + '/jobs/list').json(), {'code': 'BOSS_ACCOUNT_CONFIRMATION_REQUIRED'})
            self.assertEqual(client.post(base + '/identity', json={
                'recruiter': '离线测试账号', 'company': '离线测试公司'}).status_code, 200)
            response = client.post(base + '/jobs/list')
            self.assertEqual(response.status_code, 200, response.json())
            result = response.json()
            self.assertEqual((result['scope'], result['rows']), ('visible_page', 1))
            self.assertEqual(result['frameUrl'], 'https://www.zhipin.com/web/chat/job/list')
            self.assertEqual(result['jobs'], [{
                'id': 'demo', 'title': '离线招聘专员', 'label': None, 'status': '开放中', 'meta': [],
                'viewed': None, 'chatted': None, 'interested': None}])

    def test_platform_draft_to_single_confirmed_publish_offline(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch('boss_service.browser.paths.local_data_root', return_value=root))
        store = AccountStore(root)
        form = (Path(__file__).resolve().parents[1] / 'fixtures' / 'boss-form-probe.html').read_text(encoding='utf-8')
        fixture = root / 'delayed-publication.html'
        fixture.write_text(form.replace('<div class="user-name">', '''
<nav><button id="jobs" type="button">职位管理</button><a>沟通</a></nav>
<section hidden id="job-list"><button id="new-job" type="button">发布职位</button></section>
<section hidden id="job-form"><div class="user-name">''', 1).replace('</html>', '''
</section><script>
document.querySelector('#jobs').onclick = () => setTimeout(() => {
  document.querySelector('#job-list').hidden = false;
}, 400);
document.querySelector('#new-job').onclick = () => setTimeout(() => {
  document.querySelector('#job-list').hidden = true;
  document.querySelector('#job-form').hidden = false;
}, 400);
</script></html>''', 1), encoding='utf-8')
        observed = []

        @contextmanager
        def browser(store, key):
            with account_profile(key) as lease:
                runner = WindowsCdpRunner.start_fixture(fixture, account_path=lease.profile)
                try:
                    yield Workbench(runner, account=key, store=store)
                finally:
                    if runner.page_state() == 'trusted':
                        observed.append(runner.page.get_by_text('OFFLINE_HANDLER_RECEIVED', exact=True).count())
                    self.assertTrue(runner.close())
                    lease.confirm_stopped()

        token = 'local-browser-test-token-' * 3
        app = create_app(token=token, store=store, browser=browser)
        base = '/v1/accounts/fixture-recruiter'
        identifier = str(uuid4())
        route = base + '/publications/' + identifier
        draft = content()
        del draft['location']
        request = {'publicationId': identifier, 'content': draft}
        with TestClient(app, base_url='http://127.0.0.1',
                        headers={'Authorization': 'Bearer ' + token}) as client:
            self.assertEqual(client.post(base + '/browser').status_code, 200)
            self.assertEqual(client.post(base + '/publications/prepare', json=request).json(),
                             {'code': 'BOSS_PAGE_NOT_READY'})
            self.assertEqual(client.post(base + '/login/open', json={'entry': 'recruiter'}).status_code, 200)
            self.assertEqual(client.post(base + '/identity', json={
                'recruiter': '离线测试账号', 'company': '离线测试公司'}).status_code, 200)
            prepared = client.post(base + '/publications/prepare', json=request).json()
            self.assertEqual(prepared.get('state'), 'awaiting_confirmation', prepared)
            self.assertEqual(prepared['snapshot']['fields']['职位名称'], draft['title'])
            self.assertEqual(prepared['snapshot']['fields']['工作地址'], '杭州平台已有地址')
            self.assertEqual(client.get(route).json(), prepared)
            proof = {'digest': prepared['digest']}
            self.assertEqual(client.post(route + '/confirm', json=proof).json()['state'], 'submitted')
            self.assertEqual(client.post(route + '/confirm', json=proof).json()['state'], 'submitted')
            changed = {'publicationId': identifier, 'content': {**draft, 'title': '另一个职位'}}
            conflict = client.post(base + '/publications/prepare', json=changed)
            self.assertEqual((conflict.status_code, conflict.json()), (409, {'code': 'BOSS_PUBLICATION_ID_CONFLICT'}))
            self.assertEqual(client.delete(base + '/browser').json(), {'state': 'closed'})
            self.assertEqual(client.get(route).json()['state'], 'submitted')
        self.assertEqual(observed, [1])
