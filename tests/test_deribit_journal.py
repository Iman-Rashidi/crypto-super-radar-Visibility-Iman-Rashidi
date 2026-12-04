"""Tests for durable journal schema and stale lease recovery."""
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from independent_radar.deribit_journal import ensure_journal_tables, acquire_lock, recover_stale_locks, worker_activity_snapshot, has_unresolved_execution_intents

class JournalLeaseTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.db.row_factory=sqlite3.Row
        self.db.execute("CREATE TABLE hl_mirror_meta(key TEXT PRIMARY KEY,value TEXT)")
        ensure_journal_tables(self.db)
        self.db.execute("""CREATE TABLE hl_copy_test_runs(
            run_key TEXT PRIMARY KEY,status TEXT,updated_at TEXT,created_at TEXT,result_json TEXT)""")
        self.now=datetime(2026,12,4,16,0,tzinfo=timezone.utc)
    def tearDown(self):
        self.db.close()
    def test_failed_no_exchange_order_is_terminal_but_safe_hold_is_unresolved(self):
        for status in ("COMPLETE", "COMPLETE_RECOVERED", "FAILED_NO_EXCHANGE_ORDER"):
            self.db.execute(
                "INSERT INTO hl_deribit_execution_intents "
                "(intent_id,status,plan_json,proposed_json,created_at,updated_at,error_code) "
                "VALUES(?,?,?,?,?,?,?)",
                (status, status, "{}", "{}", self.now.isoformat(), self.now.isoformat(), ""),
            )
        self.assertFalse(has_unresolved_execution_intents(self.db))
        self.db.execute(
            "INSERT INTO hl_deribit_execution_intents "
            "(intent_id,status,plan_json,proposed_json,created_at,updated_at,error_code) "
            "VALUES(?,?,?,?,?,?,?)",
            ("pending", "SAFE_HOLD", "{}", "{}", self.now.isoformat(), self.now.isoformat(), ""),
        )
        self.assertTrue(has_unresolved_execution_intents(self.db))

    def test_schema_bootstrap_is_idempotent(self):
        ensure_journal_tables(self.db)
        names={r["name"] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"hl_deribit_execution_intents","hl_deribit_execution_orders",
                         "hl_deribit_lock_leases","hl_deribit_lock_events"} <= names)
        columns={r["name"] for r in self.db.execute("PRAGMA table_info(hl_deribit_execution_intents)")}
        self.assertIn("error_detail", columns)

    def test_error_detail_is_persisted_separately_from_exchange_code(self):
        self.db.execute("""INSERT INTO hl_deribit_execution_intents
            (intent_id,status,plan_json,proposed_json,created_at,updated_at,error_code,error_detail)
            VALUES(?,?,?,?,?,?,?,?)""",
            ("failed","SAFE_HOLD","{}","{}",self.now.isoformat(),self.now.isoformat(),
             "-32602","invalid amount: contract size mismatch"))
        row=self.db.execute("SELECT error_code,error_detail FROM hl_deribit_execution_intents WHERE intent_id='failed'").fetchone()
        self.assertEqual(row["error_code"],"-32602")
        self.assertEqual(row["error_detail"],"invalid amount: contract size mismatch")
    def test_acquire_records_owner_and_expiry(self):
        acquire_lock(self.db,"stage2_copy_test_lock","run-42",600,self.now)
        row=self.db.execute("SELECT * FROM hl_deribit_lock_leases").fetchone()
        self.assertEqual(row["owner_id"],"run-42")
        self.assertEqual(row["expires_at_utc"],(self.now+timedelta(seconds=600)).isoformat())
    def test_live_lock_is_not_cleared(self):
        acquire_lock(self.db,"stage2_copy_cycle_lock","worker-live",600,self.now)
        result=recover_stale_locks(self.db,account_flat=True,worker_inactive=True,
                                   now=self.now+timedelta(minutes=5))
        self.assertEqual(result["status"],"SAFE_HOLD")
        self.assertEqual(result["cleared"],[])
        self.assertEqual(result["held"][0]["lock_key"],"stage2_copy_cycle_lock")
        self.assertTrue(result["held"][0]["lease_present"])
        self.assertFalse(result["held"][0]["lease_expired"])
    def test_expired_lock_requires_flat_and_inactive(self):
        acquire_lock(self.db,"stage2_copy_test_lock","run-old",60,self.now)
        blocked=recover_stale_locks(self.db,account_flat=True,worker_inactive=False,
                                    now=self.now+timedelta(minutes=2))
        self.assertEqual(blocked["status"],"SAFE_HOLD")
        result=recover_stale_locks(self.db,account_flat=True,worker_inactive=True,
                                   now=self.now+timedelta(minutes=2))
        self.assertEqual(result["cleared"],["stage2_copy_test_lock"])
        event=self.db.execute("SELECT event FROM hl_deribit_lock_events").fetchone()
        self.assertEqual(event["event"],"STALE_LOCK_CLEARED")
    def test_worker_activity_stale_after_fifteen_minutes(self):
        old=(self.now-timedelta(minutes=16)).isoformat()
        self.db.execute("INSERT INTO hl_copy_test_runs VALUES(?,?,?,?,?)",
                        ("old-run","RUNNING",old,old,"{}"))
        snapshot=worker_activity_snapshot(self.db,now=self.now)
        self.assertTrue(snapshot["inactive"])
        self.assertEqual(snapshot["reason"],"WORKER_ACTIVITY_STALE")
        self.assertEqual(snapshot["age_seconds"],960)

    def test_recent_mirror_activity_blocks_recovery(self):
        old=(self.now-timedelta(hours=2)).isoformat()
        recent=(self.now-timedelta(minutes=3)).isoformat()
        self.db.execute("INSERT INTO hl_copy_test_runs VALUES(?,?,?,?,?)",
                        ("old-run","RUNNING",old,old,"{}"))
        self.db.execute("CREATE TABLE hl_source_positions(wallet TEXT,coin TEXT,updated_at TEXT)")
        self.db.execute("INSERT INTO hl_source_positions VALUES('w','BTC',?)",(recent,))
        snapshot=worker_activity_snapshot(self.db,now=self.now)
        self.assertFalse(snapshot["inactive"])
        self.assertEqual(snapshot["age_seconds"],180)

    def test_missing_activity_fails_closed(self):
        snapshot=worker_activity_snapshot(self.db,now=self.now)
        self.assertFalse(snapshot["inactive"])
        self.assertIsNone(snapshot["last_activity_at"])

    def test_cycle_legacy_lock_recovers_after_test_lock_run_was_already_marked_expired(self):
        self.db.execute("INSERT INTO hl_mirror_meta VALUES('stage2_copy_cycle_lock','old-cycle-token')")
        old_created=(self.now-timedelta(minutes=20)).isoformat()
        recently_updated=(self.now-timedelta(minutes=1)).isoformat()
        self.db.execute("INSERT INTO hl_copy_test_runs VALUES(?,?,?,?,?)",
                        ("old-run","EXPIRED_RECOVERED",recently_updated,old_created,"{}"))
        result=recover_stale_locks(self.db,account_flat=True,worker_inactive=True,
                                   allow_legacy=True,now=self.now)
        self.assertEqual(result["status"],"SAFE")
        self.assertEqual(result["cleared"],["stage2_copy_cycle_lock"])

    def test_both_legacy_locks_recover_from_same_stale_witness(self):
        self.db.execute("INSERT INTO hl_mirror_meta VALUES('stage2_copy_test_lock','old-test-token')")
        self.db.execute("INSERT INTO hl_mirror_meta VALUES('stage2_copy_cycle_lock','old-cycle-token')")
        old=(self.now-timedelta(minutes=16)).isoformat()
        self.db.execute("INSERT INTO hl_copy_test_runs VALUES(?,?,?,?,?)",
                        ("old-run","RUNNING",old,old,"{}"))
        result=recover_stale_locks(self.db,account_flat=True,worker_inactive=True,
                                   allow_legacy=True,now=self.now)
        self.assertEqual(result["status"],"SAFE")
        self.assertEqual(result["cleared"],["stage2_copy_test_lock","stage2_copy_cycle_lock"])
        remaining=self.db.execute("SELECT COUNT(*) FROM hl_mirror_meta WHERE key IN "
                                  "('stage2_copy_test_lock','stage2_copy_cycle_lock')").fetchone()[0]
        self.assertEqual(remaining,0)

    def test_legacy_lock_without_timestamp_is_recovered_only_when_safe(self):
        self.db.execute("INSERT INTO hl_mirror_meta VALUES('stage2_copy_cycle_lock','old-token')")
        old=(self.now-timedelta(minutes=16)).isoformat()
        self.db.execute("INSERT INTO hl_copy_test_runs VALUES(?,?,?,?,?)",
                        ("old-run","RUNNING",old,old,"{}"))
        blocked=recover_stale_locks(self.db,account_flat=False,worker_inactive=True,now=self.now)
        self.assertEqual(blocked["status"],"SAFE_HOLD")
        blocked_legacy=recover_stale_locks(self.db,account_flat=True,worker_inactive=True,now=self.now)
        self.assertEqual(blocked_legacy["cleared"],[])
        result=recover_stale_locks(self.db,account_flat=True,worker_inactive=True,
                                   allow_legacy=True,now=self.now)
        self.assertEqual(result["cleared"],["stage2_copy_cycle_lock"])

if __name__ == "__main__":
    unittest.main()
