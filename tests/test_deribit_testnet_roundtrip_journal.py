"""Unit tests for the one-shot Stage 9 Turso evidence journal."""
import sqlite3
import unittest

from scripts.deribit_testnet_roundtrip import (
    STAGE9_RUN_KEY, ensure_stage9_journal, update_stage9_journal,
    verify_stage9_readback,
)


class Stage9JournalTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        ensure_stage9_journal(self.db)
        self.db.execute(
            "INSERT INTO hl_deribit_testnet_roundtrips "
            "(run_key,run_id,status,instrument_name,started_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (STAGE9_RUN_KEY, "run-1", "PREFLIGHT", "BTC-PERPETUAL", "t0", "t0"),
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_write_and_readback_both_exchange_order_ids(self):
        update_stage9_journal(
            self.db, STAGE9_RUN_KEY, status="COMPLETE",
            entry_order_id="entry-1", close_order_id="exit-1",
            entry_amount="10", close_filled_amount="10",
            entry_notional_usd="10",
        )
        evidence = verify_stage9_readback(self.db, STAGE9_RUN_KEY, "entry-1", "exit-1")
        self.assertEqual(evidence["turso_readback"], "VERIFIED")
        self.assertEqual(evidence["status"], "COMPLETE")

    def test_fixed_run_key_prevents_second_execution(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "INSERT INTO hl_deribit_testnet_roundtrips "
                "(run_key,run_id,status,instrument_name,started_at,updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (STAGE9_RUN_KEY, "run-2", "PREFLIGHT", "BTC-PERPETUAL", "t1", "t1"),
            )

    def test_readback_rejects_mismatched_order_ids(self):
        update_stage9_journal(
            self.db, STAGE9_RUN_KEY, status="COMPLETE",
            entry_order_id="entry-1", close_order_id="exit-1",
        )
        with self.assertRaisesRegex(RuntimeError, "STAGE9_TURSO_FINAL_READBACK_MISMATCH"):
            verify_stage9_readback(self.db, STAGE9_RUN_KEY, "entry-other", "exit-1")


if __name__ == "__main__":
    unittest.main()
