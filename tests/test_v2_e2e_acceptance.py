import sqlite3
import unittest
from unittest.mock import patch

from scripts import v2_e2e_acceptance as acceptance


class _ConnectionProxy:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, *args, **kwargs):
        return self.connection.execute(*args, **kwargs)

    def commit(self):
        return self.connection.commit()

    def close(self):
        # The production function owns each connection; this proxy shares one
        # in-memory DB across test invocations while keeping its anchor alive.
        return None


class AcceptancePermanentLockTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.proxy = _ConnectionProxy(self.db)
        self.backend = patch.object(acceptance, "storage_backend", return_value="TURSO_CLOUD_SQLITE")
        self.connect = patch.object(acceptance, "connect_database", return_value=self.proxy)
        self.backend.start()
        self.connect.start()

    def tearDown(self):
        self.connect.stop()
        self.backend.stop()
        self.db.close()

    def test_first_claim_succeeds_and_second_invocation_is_duplicate_skip(self):
        self.assertTrue(acceptance.acquire_permanent_lock())
        self.assertFalse(acceptance.acquire_permanent_lock())
        row = self.db.execute(
            "SELECT status FROM csr_acceptance_idempotency WHERE lock_key=?",
            (acceptance.LOCK_KEY,),
        ).fetchone()
        self.assertEqual(row[0], "IN_PROGRESS")
        guard_count = self.db.execute(
            "SELECT COUNT(*) FROM csr_acceptance_claim_guard WHERE lock_key=?",
            (acceptance.LOCK_KEY,),
        ).fetchone()[0]
        self.assertEqual(guard_count, 1)

    def test_terminal_prior_attempt_is_skipped_without_reset(self):
        acceptance.acquire_permanent_lock()
        self.db.execute(
            "UPDATE csr_acceptance_idempotency SET status='FAILED_OR_UNKNOWN_NO_RETRY' WHERE lock_key=?",
            (acceptance.LOCK_KEY,),
        )
        self.db.commit()
        self.assertFalse(acceptance.acquire_permanent_lock())
        row = self.db.execute(
            "SELECT status FROM csr_acceptance_idempotency WHERE lock_key=?",
            (acceptance.LOCK_KEY,),
        ).fetchone()
        self.assertEqual(row[0], "FAILED_OR_UNKNOWN_NO_RETRY")

    def test_orphaned_claim_guard_is_skipped_without_creating_new_idempotency_record(self):
        self.db.execute(
            "CREATE TABLE csr_acceptance_claim_guard (lock_key TEXT PRIMARY KEY, claimed_at TEXT NOT NULL)"
        )
        self.db.execute(
            "INSERT INTO csr_acceptance_claim_guard(lock_key,claimed_at) VALUES(?,?)",
            (acceptance.LOCK_KEY, "prior-claim"),
        )
        self.db.commit()
        self.assertFalse(acceptance.acquire_permanent_lock())
        count = self.db.execute(
            "SELECT COUNT(*) FROM csr_acceptance_idempotency WHERE lock_key=?",
            (acceptance.LOCK_KEY,),
        ).fetchone()[0]
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
