import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from boss_service.browser.cdp import CdpConnection
from boss_service.browser.cdp_runner import WindowsCdpRunner
from boss_service.browser import local_profile
from boss_service.browser.account_profile import account_profile
from boss_service.browser.account_store import AccountStore
from boss_service.browser.workbench import Workbench
from boss_service.ports import LOGIN_URL, RECRUITER_URL
from boss_service.profile import export_profile
from boss_service.protocol import AgentError
from boss_service.session import DesktopSession, Purpose
from test_publication import content

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / 'fixtures'
FIXTURE = FIXTURES / 'browser-runner-login.html'
LOGGED_IN = FIXTURES / 'browser-runner-logged-in.html'


def assigned_scope():
    assigned = {key: str(uuid4()) for key in ('organizationId', 'ownerUserId', 'connectionId', 'sessionId')}
    return dict(assigned, provider='boss', generation=1)


class CdpRunnerEntryUnitTests(unittest.TestCase):
    def test_lazy_general_login_switches_an_existing_recruiter_entry(self):
        runner = object.__new__(WindowsCdpRunner)
        runner._lazy, runner._conn = True, None
        runner.current_url = Mock(side_effect=[RECRUITER_URL, LOGIN_URL])
        runner._open_url_without_cdp = Mock(return_value={'frameId': ''})
        self.assertEqual(runner.open_login_entry(recruiter=False), 'login_controls_ready')
        runner._open_url_without_cdp.assert_called_once_with(LOGIN_URL)


@unittest.skipUnless(os.name == 'nt' and os.environ.get('BOSS_WINDOWS_BROWSER_TESTS') == '1',
                     'Set BOSS_WINDOWS_BROWSER_TESTS=1 with Windows dependencies installed')
class WindowsRunnerTests(unittest.TestCase):
    def start(self, fixture=FIXTURE, **kwargs):
        runner = WindowsCdpRunner.start_fixture(fixture, **kwargs)
        self.addCleanup(self.finish, runner)
        return runner

    def finish(self, runner):
        if runner.profile.exists():
            self.assertTrue(runner.close())
            runner.cleanup()

    def test_recruiter_entry_waits_for_login_controls(self):
        runner = self.start()
        runner.open_recruiter()
        self.assertEqual(runner.page.url, RECRUITER_URL)
        self.assertEqual(runner.wait_for_login_entry(timeout=3, stable_for=.5), 'login_controls_ready')

    def test_transient_login_before_blank_does_not_report_ready(self):
        runner = self.start()
        runner.page.evaluate("() => { setTimeout(() => location.href = 'about:blank', 200); }")
        with self.assertRaisesRegex(AgentError, 'BOSS_LOGIN_ENTRY_NOT_READY'):
            runner.wait_for_login_entry(timeout=1.5, stable_for=.8)
        self.assertEqual(runner.page_state(), 'page_blank')
        self.assertTrue(runner.is_alive())

    def test_already_authenticated_entry_does_not_ask_for_login(self):
        runner = self.start(LOGGED_IN)
        self.assertEqual(runner.wait_for_login_entry(timeout=3, stable_for=.5), 'authenticated')

    def test_account_entry_does_not_reopen_when_site_goes_back_to_status_page(self):
        local = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch('boss_service.browser.paths.local_data_root', return_value=local))
        with account_profile('alice') as lease:
            runner = self.start(LOGGED_IN, account_path=lease.profile)
            page = runner.page
            self.assertEqual(runner.page_state(), 'page_waiting')
            self.assertEqual(page.get_by_role('link', name='打开招聘入口').get_attribute('href'), RECRUITER_URL)
            responses = ['<script>setTimeout(() => history.back(), 80)</script>']
            attempts = []

            def respond(route):
                attempts.append(route.request.url)
                route.fulfill(status=200, content_type='text/html; charset=utf-8',
                              body=responses.pop(0) if responses else '<body></body>')

            page.route(RECRUITER_URL, respond)
            with self.assertRaisesRegex(AgentError, 'BOSS_LOGIN_ENTRY_NOT_READY'):
                runner.open_login_entry(timeout=2, stable_for=.2)
            self.assertEqual(attempts, [RECRUITER_URL])
            self.assertEqual(runner.page_state(), 'page_retry')
            self.assertTrue(page.get_by_role('heading').is_visible())
            with self.assertRaisesRegex(AgentError, 'BOSS_PAGE_NOT_READY'):
                runner.verify_login()
            responses.append(LOGGED_IN.read_text(encoding='utf-8'))
            page.get_by_role('link', name='重新打开登录入口').click()
            self.assertEqual(runner.wait_for_login_entry(timeout=2, stable_for=.2), 'authenticated')
            self.assertIs(runner.page, page)
            page.goto('about:blank')
            for _ in range(14):
                runner.wait_for_input()
                if runner.page_state() == 'page_retry':
                    break
            self.assertEqual(runner.page_state(), 'page_retry')
            self.assertEqual(page.locator('code').inner_text(), 'BOSS_PAGE_BLANK')
            self.assertTrue(runner.close())
            lease.confirm_stopped()

    def test_slow_dashboard_survives_open_timeout_and_idle_without_reload(self):
        local = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch('boss_service.browser.paths.local_data_root', return_value=local))
        with account_profile('alice') as lease:
            runner = self.start(LOGGED_IN, account_path=lease.profile)
            page = runner.page
            attempts = []

            def respond(route):
                attempts.append(route.request.url)
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body='''<!doctype html>
<body><script>
  setTimeout(() => document.body.innerHTML = '<nav><button>职位管理</button><a>沟通</a></nav>', 3000);
</script></body>''')

            page.route(RECRUITER_URL, respond)
            with self.assertRaisesRegex(AgentError, 'BOSS_LOGIN_ENTRY_NOT_READY'):
                runner.open_login_entry(timeout=.75, stable_for=.2)
            for _ in range(12):
                runner.wait_for_input()
                self.assertEqual(runner.page_state(), 'trusted')
            self.assertEqual(runner.open_login_entry(timeout=2, stable_for=.2), 'authenticated')
            self.assertEqual(attempts, [RECRUITER_URL])
            self.assertTrue(runner.close())
            lease.confirm_stopped()

    def test_entry_does_not_retry_explicit_http_refusal(self):
        runner = self.start()
        attempts = []

        def reject(route):
            attempts.append(route.request.url)
            route.fulfill(status=403, content_type='text/html; charset=utf-8', body='<h1>Access denied</h1>')

        runner.page.route(RECRUITER_URL, reject)
        with self.assertRaisesRegex(AgentError, 'BOSS_LOGIN_HTTP_REJECTED'):
            runner.open_login_entry(timeout=2, stable_for=.2)
        self.assertEqual(attempts, [RECRUITER_URL])
        self.assertTrue(runner.page.get_by_role('heading', name='Access denied').is_visible())

    def test_login_identification_scoped_jpeg_and_rejects_logged_in_screenshot(self):
        runner = self.start()
        assigned = assigned_scope()
        session = DesktopSession(assigned, runner, purpose=Purpose.LOGIN)
        with self.assertRaisesRegex(AgentError, 'DESKTOP_LOGIN_NOT_VERIFIED'):
            session.verify_login()
        image, width, height = runner.capture()
        self.assertEqual((width, height), (1280, 800))
        self.assertTrue(image.startswith(b'\xff\xd8') and image.endswith(b'\xff\xd9'))
        with self.assertRaises(AgentError):
            runner.act({'kind': 'click', 'x': 1, 'y': 1}, lambda: True)
        runner.page.evaluate("document.querySelector('main').outerHTML='<nav><a>职位管理</a><a>推荐牛人</a><a><span>沟通</span></a></nav><h1>Recruiter dashboard</h1>'")
        with self.assertRaises(AgentError):
            runner.capture()
        self.assertTrue(session.verify_login()['loginVerified'])
        session.confirm_identity('Recruiter', 'Company')
        runner.page.locator('nav').evaluate('(el) => el.remove()')
        with self.assertRaisesRegex(AgentError, 'DESKTOP_LOGIN_NOT_VERIFIED'):
            session.handle({'id': 1, 'method': 'stop', 'binding': assigned, 'capture': True})
        self.assertTrue(runner.is_alive())

    def test_fixed_account_reopens_native_storage_without_importing_legacy_archive(self):
        local = Path(self.enterContext(TemporaryDirectory())).resolve()
        with patch('boss_service.browser.paths.local_data_root', return_value=local):
            legacy = local / 'profile.dpapi'
            legacy.write_bytes(b'unrelated legacy archive')
            seen = []
            for alias in ('alice', 'bob', 'alice'):
                with account_profile(alias) as lease:
                    runner = WindowsCdpRunner.start_fixture(LOGGED_IN, account_path=lease.profile)
                    try:
                        runner.open_login()
                        workbench = Workbench(runner)
                        self.assertIn('登录状态', workbench.command('verify'))
                        value = runner.page.evaluate("localStorage.getItem('fixture-session')")
                        cookies = {c['name']: c['value'] for c in runner.context.cookies()}
                        seen.append((lease.profile, value, cookies.get('fixture-auth')))
                        if len(seen) == 1:
                            runner.page.evaluate("localStorage.setItem('fixture-session','alice-only')")
                            runner.context.add_cookies([{'name': 'fixture-auth', 'value': 'alice-only',
                                                        'domain': 'www.zhipin.com', 'path': '/', 'secure': True,
                                                        'expires': time.time() + 600}])
                    finally:
                        self.assertTrue(runner.close())
                        self.assertTrue(runner.normal_exit)
                        lease.confirm_stopped()
            self.assertNotEqual(seen[0][0], seen[1][0])
            self.assertEqual([row[1:] for row in seen[:2]], [(None, None), (None, None)])
            self.assertEqual(seen[2], (seen[0][0], 'alice-only', 'alice-only'))
            self.assertEqual(legacy.read_bytes(), b'unrelated legacy archive')

    def test_session_only_cookie_persists_and_restored_account_keeps_one_page(self):
        local = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch('boss_service.browser.paths.local_data_root', return_value=local))
        with account_profile('alice') as lease:
            runner = WindowsCdpRunner.start_fixture(LOGGED_IN, account_path=lease.profile)
            try:
                runner.open_login()
                runner.context.add_cookies([{
                    'name': 'fixture-session-only', 'value': 'session-only', 'domain': 'www.zhipin.com',
                    'path': '/', 'secure': True, 'httpOnly': True,
                }])
            finally:
                self.assertTrue(runner.close())
                lease.confirm_stopped()
        with account_profile('alice') as lease:
            runner = WindowsCdpRunner.start_fixture(LOGGED_IN, account_path=lease.profile)
            try:
                cookies = {cookie['name']: cookie['value'] for cookie in runner.context.cookies()}
                self.assertEqual(cookies.get('fixture-session-only'), 'session-only')
                self.assertEqual(runner.context.pages, [runner.page])
            finally:
                self.assertTrue(runner.close())
                lease.confirm_stopped()

    def test_live_checkpoint_persists_session_cookie_before_window_close(self):
        local = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch('boss_service.browser.paths.local_data_root', return_value=local))
        with account_profile('alice') as lease:
            runner = WindowsCdpRunner.start_fixture(LOGGED_IN, account_path=lease.profile)
            try:
                runner._lazy = True
                if runner._browser_conn is None:
                    runner._browser_conn = CdpConnection(runner._browser_ws)
                runner.context.add_cookies([{
                    'name': 'fixture-live-session', 'value': 'before-close', 'domain': 'www.zhipin.com',
                    'path': '/', 'secure': True, 'httpOnly': True,
                }])
                self.assertFalse((lease.profile.parent / 'session-cookies.dpapi').exists())
                self.assertTrue(runner.wait_for_input())
                archive = lease.profile.parent / 'session-cookies.dpapi'
                self.assertTrue(archive.is_file())
                import base64
                raw = local_profile.protect(archive.read_bytes(), decrypt=True).decode('ascii')
                cookies = json.loads(base64.b64decode(raw).decode('utf-8'))
                self.assertIn('fixture-live-session', {cookie['name'] for cookie in cookies})
                self.assertTrue(runner.is_alive())
            finally:
                self.assertTrue(runner.close())
                lease.confirm_stopped()

    def test_workbench_fails_closed_on_blank_and_reuses_browser_for_job_operations(self):
        local = Path(self.enterContext(TemporaryDirectory())).resolve()
        with patch('boss_service.browser.paths.local_data_root', return_value=local), account_profile('alice') as lease:
            runner = WindowsCdpRunner.start_fixture(LOGGED_IN, account_path=lease.profile)
            try:
                store = AccountStore(local)
                workbench = Workbench(runner, account='alice', store=store)
                self.assertEqual(workbench.command('status'), 'page_waiting')
                for command in ('verify', 'screenshot', 'prepare missing.json', 'inspect demo'):
                    with self.subTest(command=command), self.assertRaisesRegex(AgentError, 'BOSS_PAGE_NOT_READY'):
                        workbench.command(command)
                self.assertEqual(list(lease.profile.parent.glob('login-*.jpg')), [])
                self.assertTrue(runner.is_alive())
                workbench.command('login')
                with self.assertRaisesRegex(AgentError, 'DESKTOP_LOGIN_INPUT_FORBIDDEN'):
                    workbench.command('screenshot')
                form = (ROOT / 'fixtures' / 'boss-form-probe.html').read_text(encoding='utf-8')
                runner.page.set_content('<nav><a>职位管理</a><a>沟通</a></nav>\n' + form)
                draft = lease.profile.parent / 'draft.json'
                draft.write_text(json.dumps(content()), encoding='utf-8')
                workbench.command('bind wrong-recruiter|离线测试公司')
                result = workbench.command(f'prepare {draft}')
                self.assertEqual(result['state'], 'needs_attention', result)
                self.assertEqual(runner.page.get_by_placeholder('请填写职位名称，如销售专员').input_value(), '')
                workbench.command('bind 离线测试账号|离线测试公司')
                result = workbench.command(f'prepare {draft}')
                self.assertEqual(set(result), {'state', 'snapshot', 'digest', 'publicationId'}, result)
                self.assertEqual(result['state'], 'awaiting_confirmation')
                self.assertEqual(runner.page.locator('#result').inner_text(), '')
                self.assertTrue(runner.is_alive())
                confirmed = workbench.submit(result['publicationId'], result['digest'])
                self.assertEqual(confirmed['state'], 'submitted', confirmed)
                self.assertEqual(runner.page.get_by_text('OFFLINE_HANDLER_RECEIVED', exact=True).count(), 1)
                reopened = Workbench(runner, account='alice', store=AccountStore(local))
                self.assertEqual(reopened.submit(result['publicationId'], result['digest'])['state'], 'submitted')
                self.assertEqual(reopened.prepare(content(), str(uuid4()))['publicationId'], result['publicationId'])
                self.assertEqual(runner.page.get_by_text('OFFLINE_HANDLER_RECEIVED', exact=True).count(), 1)
                runner.page.set_content((FIXTURES / 'inspection.html').read_text(encoding='utf-8'))
                result = workbench.command('inspect 离线测试岗位')
                self.assertEqual((result['state'], result['conclusion']), ('candidates_found', 'unknown'), result)
                self.assertTrue(runner.is_alive())
                self.assertEqual(runner.purpose, Purpose.LOGIN)
            finally:
                self.assertTrue(runner.close())
                self.assertTrue(runner.normal_exit)
                lease.confirm_stopped()

    def test_two_profiles_are_separate_and_restore_after_graceful_close(self):
        first = self.start(LOGGED_IN)
        first.page.evaluate("localStorage.setItem('fixture-session','persisted')")
        first.context.add_cookies([{'name': 'fixture-auth', 'value': 'fixture-only',
                                    'domain': 'www.zhipin.com', 'path': '/', 'secure': True,
                                    'httpOnly': True, 'expires': time.time() + 600}])
        def independent_profile():
            second = WindowsCdpRunner.start_fixture(FIXTURE)
            try:
                return second.profile, second.page.evaluate("localStorage.getItem('fixture-session')")
            finally:
                self.finish(second)
        with ThreadPoolExecutor(max_workers=1) as executor:
            second_path, value = executor.submit(independent_profile).result(timeout=60)
        self.assertNotEqual(first.profile, second_path)
        self.assertIsNone(value)
        assigned = assigned_scope()
        session = DesktopSession(assigned, first, purpose=Purpose.LOGIN)
        self.assertTrue(session.verify_login()['loginVerified'])
        session.confirm_identity('Recruiter', 'Company')
        saved = session.handle({'id': 1, 'method': 'stop', 'binding': assigned, 'capture': True})
        self.assertTrue(saved['terminationConfirmed'])
        with TemporaryDirectory() as storage, patch.object(local_profile, 'local_data_root', return_value=Path(storage)):
            path = local_profile.save_archive(saved['profileArchive'])
            with self.assertRaises(FileExistsError):
                local_profile.save_archive(saved['profileArchive'])
            self.assertNotIn(saved['profileArchive'].encode('ascii'), path.read_bytes())
            restored = local_profile.load_archive()
        resumed = self.start(LOGGED_IN, profile_archive=restored)
        self.assertNotEqual(resumed.profile, first.profile)
        self.assertEqual(resumed.page.evaluate("localStorage.getItem('fixture-session')"), 'persisted')
        self.assertEqual({c['name']: c['value'] for c in resumed.context.cookies()}.get('fixture-auth'),
                         'fixture-only')
        self.assertTrue(resumed.verify_login()['loginVerified'])

    def test_navigation_escape_and_cross_purpose_are_rejected(self):
        runner = self.start()
        with self.assertRaisesRegex(AgentError, 'DESKTOP_SESSION_PURPOSE_INVALID'):
            runner.publication_context()
        from boss_service.browser.cdp import BrowserError as Error
        with self.assertRaisesRegex(Error, 'ERR_FAILED'):
            runner.page.goto('https://example.invalid/')
        with self.assertRaises(AgentError):
            runner.capture()
        self.assertTrue(runner.close())
        self.assertFalse(runner.profile_ready)

    def test_popup_revokes_session(self):
        runner = self.start()
        runner.context.new_page()
        with self.assertRaises(AgentError):
            runner.capture()
        self.assertTrue(runner.close())
        self.assertFalse(runner.profile_ready)

    def test_cancel_and_browser_exit_do_not_export(self):
        runner = self.start(LOGGED_IN)
        assigned = assigned_scope()
        session = DesktopSession(assigned, runner, purpose=Purpose.LOGIN)
        self.assertTrue(session.verify_login()['loginVerified'])
        session.confirm_identity('Recruiter', 'Company')
        runner.context.close()
        closed = session.handle({'id': 1, 'method': 'stop', 'binding': assigned})
        self.assertTrue(closed['terminationConfirmed'])
        self.assertNotIn('profileArchive', closed)
        self.assertFalse(runner.profile_ready)
        with self.assertRaisesRegex(AgentError, 'DESKTOP_SESSION_INACTIVE'):
            session.handle({'id': 2, 'method': 'stop', 'binding': assigned, 'capture': True})

    def test_publication_prepare_and_confirm_click_fixture_at_most_once(self):
        login = self.start(LOGGED_IN)
        self.assertTrue(login.close())
        archive = export_profile(login.profile)
        runner = self.start(ROOT / 'fixtures' / 'boss-form-probe.html', purpose=Purpose.PUBLICATION,
                            profile_archive=archive)
        assigned = assigned_scope()
        session = DesktopSession(assigned, runner, purpose=Purpose.PUBLICATION)
        def command(**cmd):
            return session.handle({'id': 1, 'method': 'publication', 'binding': assigned, 'command': cmd})
        prepared = command(kind='prepare', content=content())
        self.assertEqual(prepared['state'], 'awaiting_confirmation', prepared)
        markers = runner.page.get_by_text('OFFLINE_HANDLER_RECEIVED', exact=True)
        self.assertEqual(markers.count(), 0)
        command(kind='submit', digest=prepared['digest'])
        self.assertEqual(markers.count(), 1)
        with self.assertRaises(AgentError):
            command(kind='submit', digest=prepared['digest'])
        self.assertEqual(markers.count(), 1)

    def test_read_only_inspection_does_not_claim_submission(self):
        login = self.start(LOGGED_IN)
        self.assertTrue(login.close())
        runner = self.start(FIXTURES / 'inspection.html', purpose=Purpose.INSPECTION,
                            profile_archive=export_profile(login.profile))
        assigned = assigned_scope()
        session = DesktopSession(assigned, runner, purpose=Purpose.INSPECTION)
        result = session.handle({'id': 1, 'method': 'publication', 'binding': assigned,
                                 'command': {'kind': 'inspect', 'title': '离线测试岗位'}})
        self.assertEqual((result['state'], result['conclusion']), ('candidates_found', 'unknown'), result)
        self.assertIn('同名候选职位行状态：开放中', result['evidence'])
        self.assertEqual(runner.page.locator('button.btn-sure-v2').count(), 0)


if __name__ == '__main__':
    unittest.main()
