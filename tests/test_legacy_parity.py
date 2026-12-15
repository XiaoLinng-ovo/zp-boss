"""Optional source-to-source comparisons, enabled by BOSS_LEGACY_SOURCE."""
import copy
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

from boss_service import profile, publication, protocol, session
from boss_service.publication_inspection import BossPublicationInspection
from fakes import FakeDesktop, scope
import test_publication
import test_publication_inspection
import test_sms_login


LEGACY_SOURCE = os.environ.get('BOSS_LEGACY_SOURCE')


def job(kind):
    result = test_publication.content()
    result['recruitmentType'] = kind
    if kind == 'campus_graduate':
        result.update(experience='graduate', details={'kind': kind, 'graduationYear': 'any', 'deadline': None})
    elif kind == 'internship':
        result.update(employmentType='internship', experience='graduate', salaryMin=200, salaryMax=250,
                      salaryMonths=None, details={'kind': kind, 'minimumMonths': 3, 'daysPerWeek': 3})
    elif kind == 'part_time':
        result.update(employmentType='part_time', salaryMonths=None, details={
            'kind': kind, 'settlement': '日结', 'salaryUnit': '元/时', 'deadline': '2026-12-15',
            'duration': '长期兼职', 'startDate': None, 'endDate': None, 'period': '不限时间',
            'daysPerWeek': '无要求', 'timeMode': '不限时间', 'shifts': [], 'startTime': None, 'endTime': None,
        })
    return result


@unittest.skipUnless(LEGACY_SOURCE, 'Set BOSS_LEGACY_SOURCE to compare the original source package')
class LegacyParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(LEGACY_SOURCE)
        spec = importlib.util.spec_from_file_location('_boss_legacy', source / '__init__.py',
                                                      submodule_search_locations=[str(source)])
        package = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = package
        spec.loader.exec_module(package)
        cls.old = SimpleNamespace(**{
            name: importlib.import_module('_boss_legacy.' + name)
            for name in ('profile', 'publication', 'protocol', 'session', 'sms_login', 'publication_inspection')
        })

    def outcome(self, operation):
        try:
            return operation()
        except (protocol.AgentError, self.old.protocol.AgentError) as error:
            return {'error': error.code}

    def test_four_job_types_readback_receipts_and_click_counts(self):
        for kind in publication.RECRUITMENT:
            for receipt in ('submitted', 'pending_review', 'published', 'unrecognized', 'network_lost'):
                outcomes = []
                for module in (self.old.publication, publication):
                    ui = test_publication.UI()
                    ui.result_state = receipt
                    ui.fail_result = receipt == 'network_lost'
                    agent = module.BossPublication(ui, {'sessionId': 'same', 'generation': 1}, lambda: 1)
                    with patch.object(module.secrets, 'token_hex', return_value='fixed-nonce'):
                        prepared = agent.prepare(copy.deepcopy(job(kind)))
                    self.assertEqual(ui.clicks, 0)
                    submitted = agent.submit(prepared['digest'])
                    replay = self.outcome(lambda: agent.submit(prepared['digest']))
                    reprepare = self.outcome(lambda: agent.prepare(copy.deepcopy(job(kind))))
                    outcomes.append((prepared, submitted, replay, reprepare, ui.fields, ui.clicks))
                    self.assertEqual(ui.clicks, 1)
                with self.subTest(kind=kind, receipt=receipt):
                    self.assertEqual(*outcomes)

    def test_changed_form_bad_proof_and_expired_confirmation(self):
        for condition in ('mismatch', 'identity', 'wrong_digest', 'expired', 'assistant_unavailable'):
            outcomes = []
            for module in (self.old.publication, publication):
                now = [1]
                ui = test_publication.UI()
                ui.mismatch = condition == 'mismatch'
                ui.available = condition != 'assistant_unavailable'
                agent = module.BossPublication(ui, {}, lambda: now[0])
                content = job('social_full_time')
                content['phoneExchangeAssistant'] = 'requested'
                with patch.object(module.secrets, 'token_hex', return_value='fixed-nonce'):
                    prepared = agent.prepare(content)
                if condition == 'identity':
                    ui.account['公司名称'] = 'changed'
                if condition == 'expired':
                    now[0] = 122
                proof = 'wrong' if condition == 'wrong_digest' else prepared.get('digest', '')
                outcomes.append((prepared, self.outcome(lambda: agent.submit(proof)), ui.clicks))
            with self.subTest(condition=condition):
                self.assertEqual(*outcomes)

    def test_invalid_content_has_same_error_codes(self):
        for change in ({'salaryMin': -1}, {'title': ''}, {'extra': True}, {'recruitmentType': 'unknown'}):
            content = {**job('social_full_time'), **change}
            old = self.outcome(lambda: self.old.publication.validate_content(copy.deepcopy(content)))
            new = self.outcome(lambda: publication.validate_content(copy.deepcopy(content)))
            with self.subTest(change=change):
                self.assertEqual(old, new)
                self.assertIn('error', new)

    def test_valid_profile_archives_restore_in_both_directions(self):
        files = {'Local State': b'state', 'Default/Network/Cookies': b'cookies',
                 'Default/Local Storage/leveldb/0001.ldb': b'local', 'Default/IndexedDB/db/value': b'indexed'}
        for writer, reader in ((self.old.profile, profile), (profile, self.old.profile)):
            with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
                root, target = Path(first), Path(second)
                for name, data in files.items():
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                reader.restore_profile(target, writer.export_profile(root))
                self.assertEqual({p.relative_to(target).as_posix(): p.read_bytes()
                                  for p in target.rglob('*') if p.is_file()}, files)

    def test_frame_consumption_input_and_close_match(self):
        assigned = scope()
        outcomes = []
        for module in (self.old.session, session):
            backend = FakeDesktop()
            options = {'purpose': session.Purpose.LOGIN} if module is session else {}
            agent = module.DesktopSession(assigned, backend, lambda: 1, **options)
            def call(method, **extra):
                return agent.handle({'id': 1, 'method': method, 'binding': assigned, **extra})
            with patch.object(module, 'uuid4', return_value=UUID(int=1)):
                frame = call('view')
            extra = {'sequence': frame['sequence'], 'frameId': frame['frameId'],
                     'action': {'kind': 'click', 'x': 10, 'y': 20}}
            acted = call('act', **extra)
            replay = self.outcome(lambda: call('act', **extra))
            closed = call('stop')
            outcomes.append((frame, acted, replay, closed, backend.calls))
        self.assertEqual(*outcomes)

    def test_sms_send_and_login_preserve_one_shot_effects(self):
        outcomes = []
        for workflow in (self.old.sms_login.BossSmsLogin, test_sms_login.BossSmsLogin):
            fixture = test_sms_login.SmsLoginTests()
            ui = fixture.ui(workflow)
            sent = ui.execute({'kind': 'sms_request', 'phone': '13800000000'})
            logged = ui.execute({'kind': 'sms_login', 'code': '123456'})
            replay = ui.execute({'kind': 'sms_login', 'code': '123456'})
            effects = [(node.getRoleName(), node.name) for node in fixture.clicked]
            outcomes.append((sent, logged, replay, effects))
        self.assertEqual(*outcomes)

    def test_readonly_search_conclusions_match(self):
        for labels in (['暂无数据'], ['JAVA工程师', '开放中'], ['JAVA工程师', 'JAVA工程师']):
            outcomes = []
            for workflow in (self.old.publication_inspection.BossPublicationInspection, BossPublicationInspection):
                fixture = test_publication_inspection.InspectionTests()
                fixture.setUp()
                ui = object.__new__(workflow)
                ui.__dict__.update(fixture.ui.__dict__)
                ui.nodes = Mock(return_value=[fixture.label(name) for name in labels])
                connection = Mock()
                connection.keysym_to_keycode.return_value = 36
                legacy_io = {'Xlib': SimpleNamespace(display=SimpleNamespace(Display=lambda: connection),
                    X=SimpleNamespace(KeyPress=1, KeyRelease=2),
                    XK=SimpleNamespace(string_to_keysym=lambda key: key)),
                    'gi': SimpleNamespace(), 'gi.repository': SimpleNamespace(GLib=SimpleNamespace(Error=RuntimeError))}
                with patch.dict(sys.modules, legacy_io), patch('time.sleep'):
                    result = ui.inspect('JAVA工程师')
                searches = connection.sync.call_count if workflow is not BossPublicationInspection else ui.surface.submit_search.call_count
                outcomes.append((result, searches, ui.fill.call_args_list, ui.click.call_count))
            with self.subTest(labels=labels):
                self.assertEqual(*outcomes)

    def test_probe_fixtures_are_byte_identical_to_source(self):
        original = Path(LEGACY_SOURCE).parent / 'fixtures'
        extracted = Path(__file__).parents[1] / 'fixtures'
        self.assertEqual({p.name for p in extracted.glob('*.html')}, {p.name for p in original.glob('*.html')})
        for probe in extracted.glob('*.html'):
            self.assertEqual(probe.read_bytes(), (original / probe.name).read_bytes(), probe.name)
