"""Non-secret index for persistent BOSS browser accounts."""
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3

from ..profile import _is_reparse_point
from ..protocol import AgentError
from .account_profile import PROFILE_NAME, account_key


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class AccountRecord:
    key: str
    label: str
    status: str
    created_at: str
    last_used_at: str | None
    last_ok_at: str | None
    last_error: str | None
    fail_count: int

    def public(self):
        return asdict(self)


class AccountStore:
    def __init__(self, root=None):
        from .windows_runner import local_data_root

        self.root = local_data_root() if root is None else Path(root)
        if _is_reparse_point(self.root) or not self.root.is_dir():
            raise AgentError("BOSS_ACCOUNT_STORE_UNAVAILABLE")
        self.path = self.root / "accounts.sqlite3"
        self._init()

    @contextmanager
    def _connect(self):
        for name in ("accounts.sqlite3", "accounts.sqlite3-journal", "accounts.sqlite3-wal", "accounts.sqlite3-shm"):
            path = self.root / name
            if _is_reparse_point(path) or (path.exists() and not path.is_file()):
                raise AgentError("BOSS_ACCOUNT_STORE_UNAVAILABLE")
        try:
            with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
                connection.row_factory = sqlite3.Row
                yield connection
        except sqlite3.Error:
            raise AgentError("BOSS_ACCOUNT_STORE_UNAVAILABLE") from None

    def _init(self):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS boss_accounts (
                    key TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'enabled'
                        CHECK (status IN ('enabled', 'disabled')),
                    created_at TEXT NOT NULL,
                    last_used_at TEXT,
                    last_ok_at TEXT,
                    last_error TEXT,
                    fail_count INTEGER NOT NULL DEFAULT 0
                )
            """)

            columns = [row[1] for row in db.execute("PRAGMA table_info(boss_publications)").fetchall()]
            if columns and 'fingerprint' not in columns:
                db.execute("ALTER TABLE boss_publications RENAME TO boss_publications_legacy")
            db.execute("""
                CREATE TABLE IF NOT EXISTS boss_publications (
                    account TEXT NOT NULL,
                    id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN
                        ('submitting', 'unknown', 'needs_attention', 'submitted', 'pending_review', 'published')),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (account, id),
                    UNIQUE (account, fingerprint)
                )
            """)
            legacy = db.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                "AND name = 'boss_publications_legacy'").fetchone()
            if legacy is not None:
                db.execute("""
                    INSERT OR IGNORE INTO boss_publications
                        (account, id, fingerprint, state, updated_at)
                    SELECT account, id, 'legacy:' || id, state, updated_at
                    FROM boss_publications_legacy
                """)
                db.execute("DROP TABLE boss_publications_legacy")

    def publication(self, key, publication_id, *, fingerprint=None):
        with self._connect() as db:
            row = db.execute("SELECT id AS publicationId, fingerprint, state, updated_at AS updatedAt FROM boss_publications "
                             "WHERE account = ? AND (id = ? OR fingerprint = ?) ORDER BY (id = ?) DESC LIMIT 1",
                             (key, publication_id, fingerprint, publication_id)).fetchone()
        if row is None:
            return None
        result = dict(row)
        recorded_fingerprint = result.pop('fingerprint')
        if (fingerprint is not None and result['publicationId'] == publication_id
                and not recorded_fingerprint.startswith('legacy:') and fingerprint != recorded_fingerprint):
            raise AgentError('BOSS_PUBLICATION_ID_CONFLICT')
        # An interrupted process may exit between reservation and the platform receipt.
        if result['state'] == 'submitting':
            result['state'] = 'unknown'
        return result

    def reserve_publication(self, key, publication_id, fingerprint):
        with self._connect() as db:
            if db.execute("INSERT INTO boss_publications (account, id, fingerprint, state, updated_at) "
                          "VALUES (?, ?, ?, 'submitting', ?) ON CONFLICT DO NOTHING",
                          (key, publication_id, fingerprint, _now())).rowcount != 1:
                raise AgentError('BOSS_PUBLICATION_ALREADY_ATTEMPTED')

    def finish_publication(self, key, publication_id, state):
        with self._connect() as db:
            if db.execute("UPDATE boss_publications SET state = ?, updated_at = ? "
                          "WHERE account = ? AND id = ? AND state = 'submitting'",
                          (state, _now(), key, publication_id)).rowcount != 1:
                raise AgentError('BOSS_PUBLICATION_STATE_INVALID')

    @staticmethod
    def _record(row):
        return AccountRecord(**dict(row)) if row else None

    def ensure(self, key, *, label=None):
        key = account_key(key)
        if label is not None:
            label = label.strip()
            if not label or len(label) > 128 or any(not char.isprintable() for char in label):
                raise AgentError("BOSS_ACCOUNT_LABEL_INVALID")
        with self._connect() as db:
            db.execute("INSERT OR IGNORE INTO boss_accounts (key, label, created_at) VALUES (?, ?, ?)",
                       (key, label or key, _now()))
            if label is not None:
                db.execute("UPDATE boss_accounts SET label = ? WHERE key = ?", (label, key))
            row = db.execute("SELECT * FROM boss_accounts WHERE key = ?", (key,)).fetchone()
        return self._record(row)

    def get(self, key):
        key = account_key(key)
        with self._connect() as db:
            return self._record(db.execute("SELECT * FROM boss_accounts WHERE key = ?", (key,)).fetchone())

    def list(self):
        # Index pre-existing account environments without reading browser data.
        accounts = self.root / "accounts"
        if _is_reparse_point(accounts):
            raise AgentError("BOSS_PROFILE_PATH_INVALID")
        if accounts.is_dir():
            for directory in accounts.iterdir():
                if _is_reparse_point(directory):
                    continue
                profile = directory / PROFILE_NAME
                if not directory.is_dir() or _is_reparse_point(profile) or not profile.is_dir():
                    continue
                try:
                    account_key(directory.name)
                except AgentError:
                    continue
                self.ensure(directory.name)
        with self._connect() as db:
            rows = db.execute("SELECT * FROM boss_accounts ORDER BY created_at, key").fetchall()
        return [self._record(row) for row in rows]

    def set_status(self, key, status):
        key = account_key(key)
        if status not in ("enabled", "disabled"):
            raise ValueError("invalid account status")
        with self._connect() as db:
            if not db.execute("UPDATE boss_accounts SET status = ? WHERE key = ?", (status, key)).rowcount:
                raise AgentError("BOSS_ACCOUNT_NOT_FOUND")
            return self._record(db.execute("SELECT * FROM boss_accounts WHERE key = ?", (key,)).fetchone())

    def require_enabled(self, key):
        record = self.get(key) or self.ensure(key)
        if record.status != "enabled":
            raise AgentError("BOSS_ACCOUNT_DISABLED")
        return record

    def mark_used(self, key):
        key = account_key(key)
        with self._connect() as db:
            db.execute("UPDATE boss_accounts SET last_used_at = ? WHERE key = ?", (_now(), key))

    def mark_result(self, key, *, ok, error=None):
        key = account_key(key)
        with self._connect() as db:
            if ok:
                db.execute("UPDATE boss_accounts SET last_ok_at = ?, last_error = NULL, fail_count = 0 WHERE key = ?",
                           (_now(), key))
            else:
                db.execute("UPDATE boss_accounts SET last_error = ?, fail_count = fail_count + 1 WHERE key = ?",
                           (error if re.fullmatch(r"(?:BOSS|DESKTOP)_[A-Z_]{1,72}", error or "")
                            else "BOSS_ACCOUNT_OPERATION_FAILED", key))
