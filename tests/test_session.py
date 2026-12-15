import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from boss_service.protocol import AgentError
from boss_service.session import DesktopSession, Purpose
from fakes import FakeDesktop, scope


class SessionTests(unittest.TestCase):
    def make(self, purpose=Purpose.LOGIN):
        assigned, backend = scope(), FakeDesktop()
        return assigned, backend, DesktopSession(assigned, backend, lambda: 10, purpose=purpose)

    def call(self, session, assigned, method, **extra):
        return session.handle({'id': 1, 'method': method, 'binding': assigned.copy(), **extra})

    def frame(self, session, assigned):
        return self.call(session, assigned, 'view')

    def action(self, session, assigned, action):
        frame = self.frame(session, assigned)
        return self.call(session, assigned, 'act', sequence=frame['sequence'], frameId=frame['frameId'], action=action)

    def test_status_does_not_claim_login_and_reports_fixed_purpose(self):
        assigned, _, session = self.make(Purpose.LOGIN)
        self.assertEqual(self.call(session, assigned, 'status'),
                         {'state': 'active', 'purpose': 'login', 'sequence': 0, 'loginVerified': False})

    def test_publication_session_cannot_view_or_send_generic_input(self):
        assigned, backend, session = self.make(Purpose.PUBLICATION)
        for method, extra in (('view', {}), ('act', {'sequence': 1, 'frameId': 'invalid',
                                                    'action': {'kind': 'click', 'x': 10, 'y': 10}})):
            with self.subTest(method=method), self.assertRaises(AgentError) as caught:
                self.call(session, assigned, method, **extra)
            self.assertEqual(caught.exception.code, 'DESKTOP_SESSION_PURPOSE_INVALID')
        self.assertEqual(backend.calls, [])

    def test_publication_and_inspection_sessions_reject_enter_and_pointer_input(self):
        actions = (
            {"kind": "key", "key": "Enter"},
            {"kind": "pointer", "phase": "down", "x": 10, "y": 10},
            {"kind": "drag", "points": [{"x": 10, "y": 10}, {"x": 20, "y": 20}]},
        )
        for purpose in (Purpose.PUBLICATION, Purpose.INSPECTION):
            assigned, backend, session = self.make(purpose)
            for action in actions:
                with self.subTest(purpose=purpose, action=action), self.assertRaises(AgentError) as caught:
                    self.call(session, assigned, "act", sequence=1,
                              frameId="00000000-0000-4000-8000-000000000001", action=action)
                self.assertEqual(caught.exception.code, "DESKTOP_SESSION_PURPOSE_INVALID")
            self.assertEqual(backend.calls, [])

    def test_login_input_is_denied_when_runner_does_not_confirm_login_surface(self):
        assigned, backend, session = self.make()
        backend.allow_input = False
        with self.assertRaises(AgentError) as caught:
            self.action(session, assigned, {'kind': 'click', 'x': 10, 'y': 10})
        self.assertEqual(caught.exception.code, 'DESKTOP_LOGIN_INPUT_FORBIDDEN')
        self.assertEqual(backend.calls, [])

    def test_action_frame_is_consumed_before_a_single_input(self):
        assigned, backend, session = self.make()
        frame = self.frame(session, assigned)
        request = {'id': 2, 'method': 'act', 'binding': assigned, 'sequence': frame['sequence'],
                   'frameId': frame['frameId'], 'action': {'kind': 'click', 'x': 10, 'y': 10}}
        self.assertTrue(session.handle(request)['requiresFrame'])
        with self.assertRaises(AgentError):
            session.handle(request)
        self.assertEqual(len(backend.calls), 1)

    def test_identity_confirmation_requires_verified_login_and_login_purpose(self):
        assigned, _, session = self.make()
        with self.assertRaises(AgentError):
            session.confirm_identity('Recruiter', 'Company')
        session.login_verified = True
        session.confirm_identity(' Recruiter ', ' Company ')
        self.assertEqual(session.confirmed_identity, {'recruiter': 'Recruiter', 'company': 'Company'})
        with self.assertRaises(AgentError):
            session.confirm_identity('x\nmalicious', 'Company')

    def test_profile_export_requires_confirmed_identity_and_clean_shutdown(self):
        assigned, backend, session = self.make()
        with tempfile.TemporaryDirectory() as directory:
            backend.profile = Path(directory)
            (backend.profile / 'Local State').write_text('state')
            request = {'id': 1, 'method': 'stop', 'binding': assigned, 'capture': True}
            with self.assertRaises(AgentError):
                session.handle(request)
            self.assertFalse(backend.closed)
            self.assertFalse(session.handle({'id': 2, 'method': 'status', 'binding': assigned})['loginVerified'])

            backend.profile = Path(directory)
            backend.profile_ready = True
            session.login_verified = True
            session.confirm_identity('Recruiter', 'Company')
            with patch('boss_service.profile.export_profile', return_value='archive') as export:
                result = session.handle(request)
            self.assertEqual(result['profileArchive'], 'archive')
            export.assert_called_once_with(backend.profile)

    def test_profile_is_never_exported_if_browser_shutdown_is_uncertain(self):
        assigned, backend, session = self.make()
        backend.confirmed = False
        session.login_verified = True
        session.confirm_identity('Recruiter', 'Company')
        with patch('boss_service.profile.export_profile') as export:
            result = self.call(session, assigned, 'stop', capture=True)
        self.assertEqual(result['state'], 'recovery_required')
        export.assert_not_called()

    def test_cancel_expiry_and_uncertain_shutdown_cannot_later_save(self):
        for condition in ('cancel', 'expire', 'uncertain'):
            with self.subTest(condition=condition), patch('boss_service.profile.export_profile') as export:
                assigned, backend, session = self.make()
                session.login_verified = True
                session.confirm_identity('Recruiter', 'Company')
                if condition == 'cancel':
                    self.call(session, assigned, 'stop')
                elif condition == 'expire':
                    session.clock = lambda: session.expires
                else:
                    backend.confirmed = False
                    self.assertEqual(self.call(session, assigned, 'stop', capture=True)['state'], 'recovery_required')
                    backend.confirmed = True
                with self.assertRaisesRegex(AgentError, 'DESKTOP_SESSION_INACTIVE'):
                    self.call(session, assigned, 'stop', capture=True)
                export.assert_not_called()

    def test_publication_prepare_and_submit_only_exist_on_publication_purpose(self):
        assigned, _, session = self.make(Purpose.LOGIN)
        for command in ({'kind': 'prepare', 'content': {}}, {'kind': 'submit', 'digest': 'a' * 64}):
            with self.subTest(command=command), self.assertRaises(AgentError) as caught:
                self.call(session, assigned, 'publication', command=command)
            self.assertEqual(caught.exception.code, 'DESKTOP_SESSION_PURPOSE_INVALID')


if __name__ == '__main__':
    unittest.main()
