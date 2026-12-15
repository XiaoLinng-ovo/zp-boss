import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from boss_service.browser.account_profile import account_lock, account_profile
from boss_service.browser.account_store import AccountStore
from boss_service.browser.workbench import account_browser
from boss_service.protocol import AgentError


@unittest.skipUnless(os.name == 'nt', 'Windows account locks')
class AccountsCliTests(unittest.TestCase):
    def setUp(self):
        self.local = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'LOCALAPPDATA': self.local}))

    def cli(self, *args):
        return subprocess.run([sys.executable, '-X', 'utf8', '-m', 'boss_service.browser', *args],
                              capture_output=True, encoding='utf-8', timeout=30)

    def test_add_list_disable_enable_and_isolated_browser_policy(self):
        created = self.cli('accounts', 'add', '--account', 'alice', '--label', '招聘 A')
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertEqual(json.loads(created.stdout)['worker_state'], 'not_started')
        root = Path(self.local) / 'SmartRecruit-Boss-Standalone' / 'SmartRecruit-Boss'
        self.assertFalse((root / 'accounts').exists())
        disabled = self.cli('accounts', 'disable', '--account', 'alice')
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        with patch('boss_service.browser.workbench.WindowsCdpRunner.start_account') as launch:
            with self.assertRaisesRegex(AgentError, 'BOSS_ACCOUNT_DISABLED'):
                with account_browser(AccountStore(), 'alice'):
                    self.fail('disabled browser started')
            launch.assert_not_called()
        self.assertEqual(self.cli('accounts', 'enable', '--account', 'alice').returncode, 0)
        self.assertEqual(json.loads(self.cli('accounts', 'list').stdout)[0]['label'], '招聘 A')

    def test_running_worker_blocks_status_change_in_another_process(self):
        store = AccountStore()
        store.ensure('alice')
        with account_lock('alice'):
            result = self.cli('accounts', 'disable', '--account', 'alice')
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('BOSS_ACCOUNT_IN_USE', result.stdout)
            status = json.loads(self.cli('accounts', 'show', '--account', 'alice').stdout)
            self.assertEqual(status['worker_state'], 'in_use')
        self.assertEqual(store.get('alice').status, 'enabled')

    def test_start_failure_keeps_recovery_marker_and_records_error(self):
        store = AccountStore()
        failure = AgentError('BOSS_BROWSER_START_FAILED')
        with patch('boss_service.browser.workbench.WindowsCdpRunner.start_account', side_effect=failure):
            with self.assertRaisesRegex(AgentError, failure.code):
                with account_browser(store, 'alice'):
                    self.fail('failed browser yielded')
        self.assertEqual(store.get('alice').last_error, failure.code)
        self.assertEqual(store.get('alice').fail_count, 1)
        self.assertIsNone(store.get('alice').last_ok_at)
        self.assertIsNone(store.get('alice').last_used_at)
        status = json.loads(self.cli('accounts', 'show', '--account', 'alice').stdout)
        self.assertEqual(status['worker_state'], 'recovery_required')
        with account_profile('alice', recover=True) as lease:
            lease.confirm_stopped()
