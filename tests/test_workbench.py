from contextlib import contextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from boss_service.browser import workbench
from boss_service.protocol import AgentError


class WorkbenchLifecycleTests(unittest.TestCase):
    def run_workbench(self, lines, *, normal_exit=True, open_login=False):
        events = []
        self.store = Mock()
        profile = Path('account') / 'browser-profile'
        self.runner = runner = Mock(profile=profile, normal_exit=normal_exit, profile_ready=normal_exit)
        runner.page_state.return_value = 'trusted'
        runner.verify_login.return_value = {'loginFeedback': {'reason': 'verified'}}

        @contextmanager
        def account(key, *, recover, authorize):
            events.append('locked')
            try:
                authorize(key)
                yield Mock(confirm_stopped=lambda: events.append('stopped'))
            finally:
                events.append('unlocked')

        def scan(path):
            self.assertEqual(path, profile)
            events.append('export')
            return 'archive'

        def save(archive, *, target):
            self.assertEqual(archive, 'archive')
            self.assertEqual(target.parent, profile.parent)
            self.assertTrue(target.match('backup-*.dpapi'))
            events.append('backup')

        runner.close.side_effect = lambda: events.append('close') or True
        with patch.object(workbench, 'account_profile', account), \
             patch.object(workbench, 'AccountStore', return_value=self.store), \
             patch.object(workbench.WindowsCdpRunner, 'start_account', return_value=runner), \
             patch.object(workbench, 'export_profile', side_effect=scan), \
             patch.object(workbench, 'save_archive', side_effect=save), \
             patch('sys.stdin', StringIO(lines)) as terminal, redirect_stdout(StringIO()):
            terminal.isatty = lambda: True
            try:
                workbench.serve('alice', open_login=open_login)
                return events, None
            except AgentError as error:
                return events, error.code

    def test_backup_occurs_only_after_clean_exit_while_account_is_locked(self):
        events, error = self.run_workbench('bind Recruiter|Company\nbackup-and-exit\n')
        self.assertIsNone(error)
        self.runner.open_login.assert_not_called()
        self.assertEqual(events, ['locked', 'close', 'stopped', 'export', 'backup', 'unlocked'])
        self.store.require_enabled.assert_called_once_with('alice')
        self.store.mark_used.assert_called_once_with('alice')
        self.store.mark_result.assert_called_with('alice', ok=True)

    def test_interrupted_but_stopped_browser_releases_lease_without_backup(self):
        events, error = self.run_workbench('bind Recruiter|Company\nbackup-and-exit\n', normal_exit=False)
        self.assertEqual(error, 'DESKTOP_PROFILE_SHUTDOWN_UNCLEAN')
        self.assertEqual(events, ['locked', 'close', 'stopped', 'unlocked'])

    def test_login_entry_is_explicit_and_regular_exit_does_not_write_backup(self):
        events, error = self.run_workbench('backup-and-exit\nexit\n', open_login=True)
        self.assertIsNone(error)
        self.runner.open_login_entry.assert_called_once_with(recruiter=True)
        self.assertEqual(events, ['locked', 'close', 'stopped', 'unlocked'])

    def test_operation_error_is_recorded_once_through_command(self):
        runner, record = Mock(), Mock()
        runner.open_login_entry.side_effect = AgentError('BOSS_LOGIN_ENTRY_NOT_READY')
        wb = workbench.Workbench(runner, record_result=record)
        with self.assertRaisesRegex(AgentError, 'BOSS_LOGIN_ENTRY_NOT_READY'):
            wb.command('login')
        record.assert_called_once_with(ok=False, error='BOSS_LOGIN_ENTRY_NOT_READY')

    def test_verification_retries_record_one_final_result(self):
        runner, record = Mock(), Mock()
        wb = workbench.Workbench(runner, record_result=record)
        runner.verify_login.side_effect = [AgentError('DESKTOP_LOGIN_NOT_VERIFIED')] * 3
        with self.assertRaisesRegex(AgentError, 'DESKTOP_LOGIN_NOT_VERIFIED'):
            wb.verify(attempts=3)
        self.assertEqual(runner.verify_login.call_count, 3)
        record.assert_called_once_with(ok=False, error='DESKTOP_LOGIN_NOT_VERIFIED')

    def test_recruiter_entry_does_not_claim_a_verified_login(self):
        runner, record = Mock(), Mock()
        runner.open_login_entry.return_value = 'login_controls_ready'
        wb = workbench.Workbench(runner, record_result=record)
        self.assertIn('登录控件已稳定显示', wb.command('recruiter'))
        runner.open_login_entry.assert_called_once_with(recruiter=True)
        record.assert_not_called()
        wb.command('general-login')
        runner.open_login_entry.assert_called_with(recruiter=False)
        record.assert_not_called()

    def test_unready_entry_never_prompts_for_login(self):
        runner, record = Mock(), Mock()
        runner.open_login_entry.side_effect = AgentError('BOSS_LOGIN_ENTRY_NOT_READY')
        wb = workbench.Workbench(runner, record_result=record)
        with self.assertRaisesRegex(AgentError, 'BOSS_LOGIN_ENTRY_NOT_READY'):
            wb.command('login')
        record.assert_called_once_with(ok=False, error='BOSS_LOGIN_ENTRY_NOT_READY')
