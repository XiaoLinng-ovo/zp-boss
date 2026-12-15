from contextlib import redirect_stdout
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
from types import SimpleNamespace

from boss_service.browser import __main__ as cli
from boss_service.browser import native_login
from boss_service.browser.cdp_runner import WindowsCdpRunner
from boss_service.protocol import AgentError
from boss_service.session import Purpose


class NativeLoginCommandTests(unittest.TestCase):
    def test_account_runner_uses_the_cdp_runner_and_existing_profile(self):
        lease = SimpleNamespace(active=True, profile=Path('C:/accounts/alice/browser-profile'))
        with patch.object(WindowsCdpRunner, '_start') as start:
            self.assertIs(WindowsCdpRunner.start_account(lease), start.return_value)
        start.assert_called_once_with(Purpose.LOGIN, None, False, 'chrome', fixture=None,
                                      account_path=lease.profile)

    def test_missing_system_chrome_does_not_fall_back_to_another_browser(self):
        local = Path(self.enterContext(TemporaryDirectory())).resolve()
        profile = local / 'accounts' / 'alice' / 'browser-profile'
        profile.mkdir(parents=True)
        lease = SimpleNamespace(active=True, profile=profile)
        with patch('boss_service.browser.paths.local_data_root', return_value=local), \
             patch.object(WindowsCdpRunner, 'profile_processes', return_value=set()), \
             patch.object(native_login, 'installed_chrome', side_effect=AgentError('BOSS_NATIVE_CHROME_NOT_FOUND')):
            with self.assertRaisesRegex(AgentError, 'BOSS_NATIVE_CHROME_NOT_FOUND'):
                WindowsCdpRunner.start_account(lease)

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

    def test_human_login_uses_shared_native_cdp_runner_without_terminal_commands(self):
        runner = MagicMock()
        runner.is_alive.side_effect = [True, False]
        workbench = MagicMock(runner=runner)
        browser = MagicMock()
        browser.__enter__.return_value = workbench
        with patch('boss_service.browser.account_store.AccountStore') as store, \
             patch('boss_service.browser.workbench.account_browser', return_value=browser) as account_browser, \
             redirect_stdout(io.StringIO()):
            native_login.open_native_login('alice', recruiter_entry=False)
        store.assert_called_once_with()
        account_browser.assert_called_once_with(store.return_value, 'alice')
        workbench.command.assert_called_once_with('general-login')
        runner.wait_for_input.assert_called_once_with()
