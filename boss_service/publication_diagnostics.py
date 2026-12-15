"""Opt-in publication evidence in a caller-provisioned private directory."""
import json
import os
from pathlib import Path
import sys
import time


class PublicationDiagnostics:
    def __init__(self, session_id, ui, capture, *, directory: Path):
        self.session_id, self.ui, self.capture = session_id, ui, capture
        self.started = time.monotonic()
        self.sequence = 0
        self.directory = directory / session_id

    def __call__(self, stage, **detail):
        self.sequence += 1
        summary = {"publicationDiagnostic": 1, "sessionId": self.session_id,
                   "sequence": self.sequence, "stage": stage,
                   "elapsedMs": round((time.monotonic() - self.started) * 1000), **detail}
        evidence = dict(summary)
        errors = []
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.directory, 0o700)
            if stage in ("before_click", "after_click", "result", "exception"):
                image, width, height = self.capture()
                filename = f"{self.sequence:03d}-{stage}.jpg"
                with os.fdopen(os.open(self.directory / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                    file.write(image)
                evidence["screenshot"] = {"file": filename, "width": width, "height": height}
        except Exception as error:
            errors.append(type(error).__name__)
        if stage in ("before_click", "after_click", "result", "exception"):
            try:
                evidence["platform"] = self.ui.publication_evidence()
            except Exception as error:
                errors.append(type(error).__name__)
        try:
            filename = f"{self.sequence:03d}-{stage}.json"
            with os.fdopen(os.open(self.directory / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
                json.dump({**evidence, "captureErrors": errors}, file, ensure_ascii=True)
        except Exception as error:
            errors.append(type(error).__name__)
        # Do not log raw platform text, screenshots, URLs, identities or form values.
        print(json.dumps({**summary, "captureErrors": errors}), file=sys.stderr, flush=True)
