import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from boss_service.browser.account_profile import account_key, account_lock, account_profile, worker_state
from boss_service.protocol import AgentError


class AccountKeyTests(unittest.TestCase):
    def test_only_safe_canonical_aliases_are_allowed(self):
        self.assertEqual(account_key('recruiter-a_1'), 'recruiter-a_1')
        for alias in ('', 'Recruiter', '../alice', 'alice ', 'con', 'lpt1', 'a' * 65):
            with self.subTest(alias=alias), self.assertRaisesRegex(AgentError, 'BOSS_ACCOUNT_KEY_INVALID'):
                account_key(alias)


@unittest.skipUnless(os.name == 'nt' and os.environ.get('BOSS_WINDOWS_BROWSER_TESTS') == '1',
                     'Set BOSS_WINDOWS_BROWSER_TESTS=1 with Windows dependencies installed')
class AccountProfileTests(unittest.TestCase):
    def setUp(self):
        local = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'LOCALAPPDATA': local}))
        self.root = Path(local).resolve() / 'SmartRecruit-Boss-Standalone' / 'SmartRecruit-Boss'

    def worker(self, alias, *, crash=False):
        program = '''
import os, sys
from boss_service.browser.account_profile import account_profile
from boss_service.protocol import AgentError
try:
    with account_profile(sys.argv[1]) as lease:
        if sys.argv[2] == 'True':
            os._exit(23)
        print(lease.profile)
        lease.confirm_stopped()
except AgentError as error:
    print(error.code)
'''
        return subprocess.run([sys.executable, '-X', 'utf8', '-c', program, alias, str(crash)],
                              capture_output=True, encoding='utf-8', timeout=30)

    def test_cross_process_lock_is_account_scoped_and_outlives_stop_confirmation(self):
        with account_profile('alice') as lease:
            self.assertEqual(self.worker('alice').stdout.strip(), 'BOSS_ACCOUNT_IN_USE')
            bob = self.worker('bob')
            self.assertEqual(bob.returncode, 0, bob.stderr)
            self.assertEqual(Path(bob.stdout.strip()), self.root / 'accounts' / 'bob' / 'browser-profile')
            lease.confirm_stopped()
            self.assertEqual(self.worker('alice').stdout.strip(), 'BOSS_ACCOUNT_IN_USE')
        self.assertEqual(Path(self.worker('alice').stdout.strip()), lease.profile)

    def test_abrupt_exit_reopens_same_profile_only_after_browser_stops(self):
        self.assertEqual(self.worker('alice', crash=True).returncode, 23)
        account = self.root / 'accounts' / 'alice'
        self.assertTrue((account / 'worker.dirty').exists())
        self.assertEqual(worker_state('alice'), 'recovery_required')
        with patch('boss_service.browser.cdp_runner.WindowsCdpRunner.profile_processes',
                   return_value={object()}):
            with self.assertRaisesRegex(AgentError, 'BOSS_ACCOUNT_RECOVERY_REQUIRED'), account_profile('alice', recover=True):
                self.fail('running browser was taken over')
        with account_profile('alice') as lease:
            self.assertEqual(lease.profile, account / 'browser-profile')
            lease.confirm_stopped()
        self.assertFalse((account / 'worker.dirty').exists())
        self.assertEqual(worker_state('alice'), 'idle')

    def test_worker_state_does_not_create_new_profile(self):
        self.assertEqual(worker_state('alice'), 'not_started')
        self.assertFalse((self.root / 'accounts').exists())
        with account_lock('alice'):
            self.assertEqual(worker_state('alice'), 'in_use')
        self.assertEqual(worker_state('alice'), 'not_started')
