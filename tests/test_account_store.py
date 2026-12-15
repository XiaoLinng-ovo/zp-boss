from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import sqlite3
import unittest
from uuid import uuid4

from boss_service.browser.account_store import AccountStore
from boss_service.protocol import AgentError


class AccountStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.store = AccountStore(self.root)

    def test_metadata_lifecycle(self):
        self.store.ensure("alice", label="招聘账号 A")
        self.store.ensure("bob", label="招聘账号 B")
        self.store.mark_used("alice")
        self.store.mark_result("alice", ok=False, error="BOSS_PAGE_BLANK")
        failed = self.store.get("alice")
        self.assertIsNotNone(failed.last_used_at)
        self.assertIsNone(failed.last_ok_at)
        self.assertEqual(failed.fail_count, 1)
        self.assertEqual(failed.last_error, "BOSS_PAGE_BLANK")
        self.assertIsNone(self.store.get("bob").last_used_at)
        self.store.mark_result("alice", ok=True)
        reopened = AccountStore(self.root)
        ready = reopened.get("alice")
        self.assertEqual(ready.fail_count, 0)
        self.assertEqual(ready.label, "招聘账号 A")
        self.assertNotIn("cookie", ready.public())
        self.assertNotIn("is_logged_in", ready.public())
        self.assertIsNotNone(ready.last_ok_at)
        reopened.mark_result("alice", ok=False, error="unexpected raw browser error: cookie=secret")
        self.assertEqual(reopened.get("alice").last_error, "BOSS_ACCOUNT_OPERATION_FAILED")
        self.assertEqual(reopened.get("alice").last_ok_at, ready.last_ok_at)

    def test_disabled_account_cannot_be_acquired(self):
        with self.assertRaisesRegex(AgentError, "BOSS_ACCOUNT_NOT_FOUND"):
            self.store.set_status("alice", "disabled")
        self.store.ensure("alice")
        self.store.set_status("alice", "disabled")
        self.store.ensure("alice", label="new label")
        with self.assertRaisesRegex(AgentError, "BOSS_ACCOUNT_DISABLED"):
            self.store.require_enabled("alice")
        self.store.set_status("alice", "enabled")
        self.assertEqual(self.store.require_enabled("alice").label, "new label")

    def test_parallel_failures_do_not_lose_updates(self):
        self.store.ensure("alice")
        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(lambda _: self.store.mark_result("alice", ok=False), range(20)))
        self.assertEqual(self.store.get("alice").fail_count, 20)

    def test_existing_profiles_are_indexed_without_becoming_verified(self):
        (Path(self.root) / 'accounts' / 'alice' / 'browser-profile').mkdir(parents=True)
        (Path(self.root) / 'accounts' / 'NotAnAlias' / 'browser-profile').mkdir(parents=True)
        self.assertEqual([record.key for record in self.store.list()], ['alice'])
        self.assertIsNone(self.store.get('alice').last_ok_at)

    def test_publication_attempt_is_persistent_and_content_deduplicated(self):
        publication_id = str(uuid4())
        other_id = str(uuid4())
        self.store.reserve_publication('alice', publication_id, 'same-content')
        self.assertEqual(self.store.publication('alice', publication_id)['state'], 'unknown')
        self.store.finish_publication('alice', publication_id, 'published')
        self.assertEqual(self.store.publication('alice', publication_id)['state'], 'published')
        self.assertEqual(self.store.publication('alice', other_id, fingerprint='same-content')['publicationId'],
                         publication_id)
        with self.assertRaisesRegex(AgentError, 'BOSS_PUBLICATION_ALREADY_ATTEMPTED'):
            self.store.reserve_publication('alice', other_id, 'same-content')

    def test_legacy_publication_table_is_migrated_without_losing_result(self):
        old_id = str(uuid4())
        path = Path(self.root) / 'legacy.sqlite3'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE boss_accounts (key TEXT PRIMARY KEY, label TEXT NOT NULL, "
                       "status TEXT NOT NULL, created_at TEXT NOT NULL, last_used_at TEXT, "
                       "last_ok_at TEXT, last_error TEXT, fail_count INTEGER NOT NULL)")
            db.execute("CREATE TABLE boss_publications (account TEXT NOT NULL, id TEXT NOT NULL, "
                       "state TEXT NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(account, id))")
            db.execute("INSERT INTO boss_publications VALUES ('alice', ?, 'published', '2026-01-01T00:00:00+00:00')",
                       (old_id,))
        self.store.path.unlink()
        path.replace(Path(self.root) / 'accounts.sqlite3')
        migrated = AccountStore(self.root)
        self.assertEqual(migrated.publication('alice', old_id)['state'], 'published')
        self.assertEqual(migrated.publication('alice', old_id, fingerprint='new-client-digest')['state'], 'published')
        with closing(sqlite3.connect(migrated.path)) as db:
            columns = [row[1] for row in db.execute('PRAGMA table_info(boss_publications)')]
        self.assertIn('fingerprint', columns)
