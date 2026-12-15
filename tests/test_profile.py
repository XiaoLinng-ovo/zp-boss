import base64
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from boss_service.profile import export_profile, restore_profile
from boss_service.protocol import AgentError
from boss_service.ports import LOGIN_URL
from boss_service.session import DesktopSession, Purpose


class ProfileTests(unittest.TestCase):
    def test_roundtrip_includes_cookies_and_storage_not_cache_locks_or_downloads(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            root, target = Path(first), Path(second)
            for name in ["Local State", "Default/Network/Cookies", "Default/Local Storage/leveldb/0001.ldb",
                         "Default/IndexedDB/db/value", "Default/Cache/item", "SingletonLock", "downloads/resume.pdf"]:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"synthetic-secret")
            archive = export_profile(root)
            restore_profile(target, archive)
            self.assertEqual((target / "Default/Network/Cookies").read_bytes(), b"synthetic-secret")
            self.assertTrue((target / "Default/Local Storage/leveldb/0001.ldb").exists())
            for name in ["Default/Cache/item", "SingletonLock", "downloads/resume.pdf"]:
                self.assertFalse((target / name).exists())

    def archive(self, name, kind=tarfile.REGTYPE):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            member = tarfile.TarInfo(name)
            member.type = kind
            member.size = 1 if kind == tarfile.REGTYPE else 0
            member.linkname = "../../escape" if kind == tarfile.SYMTYPE else ""
            archive.addfile(member, io.BytesIO(b"x") if member.size else None)
        return base64.b64encode(output.getvalue()).decode()

    def test_restore_rejects_paths_links_unrecognized_files_and_corruption(self):
        for archive in [self.archive("../../escape"), self.archive("/tmp/escape"),
                        self.archive("Default/Network/../../escape"), self.archive("Default/Network/link", tarfile.SYMTYPE),
                        self.archive("Default/Cache/file"), self.archive("Default/Network/CON"),
                        self.archive("Default/Network/trailing."), self.archive("Default/Network/bad:name"),
                        self.archive("Default/Network//double"), "!bad!", "eA=="]:
            with self.subTest(archive=archive[:20]), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(AgentError):
                    restore_profile(Path(directory), archive)

    def test_limits_apply_before_writing_large_profile(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            (Path(first) / "Local State").write_bytes(b"secret")
            archive = export_profile(Path(first))
            with patch("boss_service.profile.MAX_EXPANDED", 3):
                with self.assertRaises(AgentError):
                    restore_profile(Path(second), archive)
                with self.assertRaises(AgentError):
                    export_profile(Path(first))

    def test_restore_rejects_case_aliases_in_windows_file_and_directory_paths(self):
        for paths in (("Default/Network/Cookies", "Default/Network/cookies"),
                      ("Default/Network/Folder/first", "Default/Network/folder/second")):
            output = io.BytesIO()
            with tarfile.open(fileobj=output, mode="w:gz") as archive:
                for name in paths:
                    archive.addfile(tarfile.TarInfo(name))
            encoded = base64.b64encode(output.getvalue()).decode("ascii")
            with self.subTest(paths=paths), tempfile.TemporaryDirectory() as directory:
                with self.assertRaisesRegex(AgentError, "DESKTOP_PROFILE_INVALID"):
                    restore_profile(Path(directory), encoded)

    def test_restore_does_not_modify_nonempty_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            existing = target / "Default" / "Preferences"
            existing.parent.mkdir()
            existing.write_bytes(b"keep")
            with self.assertRaisesRegex(AgentError, "DESKTOP_PROFILE_INVALID"):
                restore_profile(target, self.archive("Local State"))
            self.assertEqual(existing.read_bytes(), b"keep")
            self.assertFalse((target / "Local State").exists())

    def test_login_start_url_matches_legacy(self):
        self.assertEqual(LOGIN_URL, "https://www.zhipin.com/web/user/?ka=header-login")

    def test_forced_shutdown_never_exports_a_profile_even_if_all_processes_are_gone(self):
        assigned = {name: str(uuid4()) for name in ("organizationId", "ownerUserId", "connectionId", "sessionId")}
        assigned.update(provider="boss", generation=1)
        class ForcedDesktop:
            profile_ready = False
            def verify_login(self):
                return {'loginVerified': True}
            def close(self):
                return True
        session = DesktopSession(assigned, ForcedDesktop(), purpose=Purpose.LOGIN)
        session.login_verified = True
        session.confirm_identity("Recruiter", "Company")
        with patch("boss_service.profile.export_profile") as export:
            with self.assertRaisesRegex(AgentError, "DESKTOP_PROFILE_SHUTDOWN_UNCLEAN"):
                session.handle({"id": 1, "method": "stop", "binding": assigned, "capture": True})
            export.assert_not_called()
        self.assertEqual(session.state, "closed")

    def test_profile_can_only_be_exported_once_per_live_session(self):
        assigned = {name: str(uuid4()) for name in ("organizationId", "ownerUserId", "connectionId", "sessionId")}
        assigned.update(provider="boss", generation=1)
        class ReadyDesktop:
            profile_ready = True
            profile = Path("unused")
            def verify_login(self):
                return {'loginVerified': True}
            def close(self):
                return True
        session = DesktopSession(assigned, ReadyDesktop(), purpose=Purpose.LOGIN)
        session.login_verified = True
        session.confirm_identity("Recruiter", "Company")
        with patch("boss_service.profile.export_profile", return_value="archive") as export:
            first = session.handle({"id": 1, "method": "stop", "binding": assigned, "capture": True})
            self.assertEqual(first["profileArchive"], "archive")
            with self.assertRaisesRegex(AgentError, "DESKTOP_SESSION_INACTIVE"):
                session.handle({"id": 2, "method": "stop", "binding": assigned, "capture": True})
        export.assert_called_once_with(Path("unused"))
        self.assertIsNone(session.confirmed_identity)
