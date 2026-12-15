import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from boss_service.publication_diagnostics import PublicationDiagnostics


class DiagnosticsTests(unittest.TestCase):
    def test_private_evidence_and_sanitized_log(self):
        with tempfile.TemporaryDirectory() as root:
            ui = SimpleNamespace(publication_evidence=lambda: {"feedback": ["private-platform-text"]})
            diagnostics = PublicationDiagnostics("test-session", ui, lambda: (b"jpg", 1280, 800), directory=Path(root))
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                diagnostics("before_click")
                diagnostics("action_returned", accepted=True)
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("private-platform-text", err.getvalue())
            self.assertTrue(json.loads(err.getvalue().splitlines()[1])["accepted"])
            evidence = json.loads((diagnostics.directory / "001-before_click.json").read_text())
            self.assertEqual(evidence["platform"]["feedback"], ["private-platform-text"])
            self.assertEqual((diagnostics.directory / "001-before_click.jpg").read_bytes(), b"jpg")
            self.assertFalse((diagnostics.directory / "002-action_returned.jpg").exists())
            if os.name != "nt":
                self.assertEqual(diagnostics.directory.stat().st_mode & 0o777, 0o700)
                self.assertEqual((diagnostics.directory / "001-before_click.json").stat().st_mode & 0o777, 0o600)

    def test_capture_failure_preserves_platform_evidence(self):
        def fail():
            raise RuntimeError("private-error-text")
        with tempfile.TemporaryDirectory() as root:
            diagnostics = PublicationDiagnostics("test-session", SimpleNamespace(publication_evidence=lambda: {"nodeCount": 1}),
                                                 fail, directory=Path(root))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                diagnostics("after_click")
            value = json.loads((diagnostics.directory / "001-after_click.json").read_text())
            self.assertEqual(value["platform"], {"nodeCount": 1})
            self.assertEqual(value["captureErrors"], ["RuntimeError"])
            self.assertNotIn("private-error-text", err.getvalue())
