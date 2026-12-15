from contextlib import redirect_stdout
import io
import os
from pathlib import Path
from subprocess import DEVNULL
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from boss_service.browser import __main__ as cli
from boss_service.browser import native_login
from boss_service.browser.account_profile import worker_state
from boss_service.browser.account_store import AccountStore
from boss_service.browser.windows_runner import WindowsPlaywrightRunner
from boss_service.ports import LOGIN_URL, RECRUITER_URL
from boss_service.protocol import AgentError
from boss_service.session import Purpose


class NativeLoginCommandTests(unittest.TestCase):
    def test_account_runner_uses_the_native_chrome_executable_and_existing_profile(self):
        chrome = Path('C:/Program Files/Google/Chrome/Application/chrome.exe')
        lease = SimpleNamespace(active=True, profile=Path('C:/accounts/alice/browser-profile'))
        with patch.object(native_login, 'installed_chrome', return_value=chrome) as locate:
            with patch.object(WindowsPlaywrightRunner, '_start') as start:
                self.assertIs(WindowsPlaywrightRunner.start_account(lease), start.return_value)
        locate.assert_called_once_with()
        start.assert_called_once_with(Purpose.LOGIN, None, False, 'chrome', fixture=None,
                                      account_path=lease.profile, executable_path=chrome)

    def test_missing_system_chrome_does_not_fall_back_to_another_browser(self):
        lease = SimpleNamespace(active=True, profile=Path('C:/accounts/alice/browser-profile'))
        with patch.object(native_login, 'installed_chrome', side_effect=AgentError('BOSS_NATIVE_CHROME_NOT_FOUND')):
            with patch.object(WindowsPlaywrightRunner, '_start') as start:
                with self.assertRaisesRegex(AgentError, 'BOSS_NATIVE_CHROME_NOT_FOUND'):
                    WindowsPlaywrightRunner.start_account(lease)
        start.assert_not_called()

    def test_login_and_its_alias_use_native_browser(self):
        for command, entry, recruiter in (('login', [], True), ('native-login', ['--general-entry'], False)):
            with self.subTest(command=command):
                with patch('sys.argv', ['boss_service.browser', command, '--account', 'alice', *entry]):
                    with patch.object(cli, 'open_native_login') as launch, patch.object(cli, 'serve') as workbench:
                        self.assertEqual(cli.main(), 0)
                launch.assert_called_once_with('alice', recruiter_entry=recruiter)
                workbench.assert_not_called()

    def test_login_requires_an_explicit_account(self):
        with patch('sys.argv', ['boss_service.browser', 'login']), patch('sys.stderr', io.StringIO()):
            with patch.object(cli, 'open_native_login') as launch, self.assertRaises(SystemExit) as error:
                cli.main()
        self.assertEqual(error.exception.code, 2)
        launch.assert_not_called()


@unittest.skipUnless(os.name == 'nt', 'Windows account locks')
class NativeLoginLifecycleTests(unittest.TestCase):
    def setUp(self):
        local = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'LOCALAPPDATA': local, 'TEST_PRIVATE_TOKEN': 'secret'}))
        self.store = AccountStore()
        self.chrome = Path(local) / 'Chrome' / 'chrome.exe'
        self.enterContext(patch.object(native_login, 'installed_chrome', return_value=self.chrome))
        self.launch = self.enterContext(patch.object(native_login.subprocess, 'Popen'))
        self.sleep = self.enterContext(patch.object(native_login, 'sleep'))
        self.find_processes = self.enterContext(patch(
            'boss_service.browser.windows_runner.WindowsPlaywrightRunner.profile_processes', return_value=set()))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))

    def test_reopen_reuses_same_profile_without_touching_other_account(self):
        alice = self.store.root / 'accounts' / 'alice' / 'browser-profile'
        bob = self.store.root / 'accounts' / 'bob' / 'browser-profile'
        fake_state = 'fixture-session'

        def wait():
            key = 'bob' if self.launch.call_count == 3 else 'alice'
            self.assertEqual(worker_state(key), 'in_use')
            with self.assertRaisesRegex(AgentError, 'BOSS_ACCOUNT_IN_USE'):
                native_login.open_native_login(key)
            if self.launch.call_count == 1:
                (alice / fake_state).write_text('alice-only', encoding='ascii')
            elif self.launch.call_count == 2:
                self.assertEqual((alice / fake_state).read_text(encoding='ascii'), 'alice-only')
            else:
                self.assertFalse((bob / fake_state).exists())
            return 0

        self.launch.return_value.wait.side_effect = wait
        for key, profile, recruiter, url in (('alice', alice, True, RECRUITER_URL),
                                             ('alice', alice, True, RECRUITER_URL),
                                             ('bob', bob, False, LOGIN_URL)):
            native_login.open_native_login(key, recruiter_entry=recruiter)
            args, kwargs = self.launch.call_args
            self.assertEqual(args[0], [str(self.chrome), f'--user-data-dir={profile}', '--no-first-run',
                                       '--no-default-browser-check', '--disable-background-mode', '--new-window', url])
            self.assertNotIn('TEST_PRIVATE_TOKEN', kwargs['env'])
            self.assertEqual([kwargs[name] for name in ('stdin', 'stdout', 'stderr')], [DEVNULL] * 3)
            self.assertEqual(worker_state(key), 'idle')
            self.assertIsNotNone(self.store.get(key).last_used_at)
            self.assertIsNone(self.store.get(key).last_ok_at)

    def test_disabled_account_is_not_opened(self):
        self.store.ensure('alice')
        self.store.set_status('alice', 'disabled')
        with self.assertRaisesRegex(AgentError, 'BOSS_ACCOUNT_DISABLED'):
            native_login.open_native_login('alice')
        self.launch.assert_not_called()
        self.assertEqual(worker_state('alice'), 'not_started')

    def test_failed_spawn_releases_lease_without_claiming_use(self):
        self.launch.side_effect = OSError('Chrome failed to start')
        with self.assertRaisesRegex(AgentError, 'BOSS_NATIVE_BROWSER_START_FAILED'):
            native_login.open_native_login('alice')
        self.assertEqual(worker_state('alice'), 'idle')
        self.assertIsNone(self.store.get('alice').last_used_at)

    def test_close_waits_for_profile_process_to_exit(self):
        self.find_processes.side_effect = [set(), {object()}, set()]
        self.launch.return_value.wait.return_value = 0
        native_login.open_native_login('alice')
        self.sleep.assert_called_once_with(0.2)
        self.assertEqual(worker_state('alice'), 'idle')

    def test_profile_stays_dirty_if_process_survives_close(self):
        self.find_processes.side_effect = [set(), {object()}, {object()}]
        self.launch.return_value.wait.return_value = 0
        with patch.object(native_login, 'monotonic', side_effect=[0, 5]):
            with self.assertRaisesRegex(AgentError, 'BOSS_ACCOUNT_RECOVERY_REQUIRED'):
                native_login.open_native_login('alice')
        self.assertEqual(worker_state('alice'), 'recovery_required')
        with self.assertRaisesRegex(AgentError, 'BOSS_ACCOUNT_RECOVERY_REQUIRED'):
            native_login.open_native_login('alice')
        self.launch.assert_called_once()

    def test_index_write_failure_keeps_lease_until_browser_exit(self):
        def wait():
            self.assertEqual(worker_state('alice'), 'in_use')
            return 0

        self.launch.return_value.wait.side_effect = wait
        with patch.object(AccountStore, 'mark_used', side_effect=AgentError('BOSS_ACCOUNT_STORE_UNAVAILABLE')):
            with self.assertRaisesRegex(AgentError, 'BOSS_ACCOUNT_STORE_UNAVAILABLE'):
                native_login.open_native_login('alice')
        self.launch.return_value.wait.assert_called_once_with()
        self.assertEqual(worker_state('alice'), 'idle')
