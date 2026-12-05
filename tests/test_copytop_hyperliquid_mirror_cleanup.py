"""Safety tests for removing the exact Issue-115 synthetic Hyperliquid leader."""
import json, tempfile, unittest
from pathlib import Path
from unittest.mock import Mock
from copytop_hyperliquid_mirror import CopyTopHyperliquidMirror

SYNTHETIC = "0x0000000000000000000000000000000000000115"

class SyntheticLeaderCleanupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "mirror.sqlite3")
        self.executor = Mock()
        self.executor.orders_enabled = False
        self.executor.get_position.return_value = {"size": "0"}
        self.mirror = CopyTopHyperliquidMirror(self.path, executor=self.executor, execute_enabled=False)

    def tearDown(self):
        self.temp.cleanup()

    def test_removes_only_synthetic_identity_and_zeroed_test_ledger_rows(self):
        with self.mirror.db() as conn:
            conn.execute("INSERT INTO hl_mirror_leaders(wallet,label,status,loss_streak,score,updated_at,profile_json) VALUES(?,?,?,?,?,?,?)",
                (SYNTHETIC, "Synthetic Issue-115 Test Leader", "ACTIVE", 0, 95, "2026-12-05T00:00:00Z", "{}"))
            conn.execute("INSERT INTO hl_source_positions(wallet,coin,source_size,source_value_usd,dex,mirror_armed,updated_at) VALUES(?,?,?,?,?,?,?)",
                (SYNTHETIC, "BTC", "0", "0", "", 0, "2026-12-05T00:00:00Z"))
            conn.execute("INSERT INTO hl_mirror_events(event_key,wallet,coin,action,status,payload_json,created_at) VALUES(?,?,?,?,?,?,?)",
                ("synthetic-event", SYNTHETIC, "BTC", "TEST", "TEST", "{}", "2026-12-05T00:00:00Z"))
            conn.execute("INSERT INTO hl_mirror_meta(key,value) VALUES(?,?)",
                ("last_leader_decisions", json.dumps([{"wallet": SYNTHETIC, "decision": "ELIGIBLE"}])))
            conn.execute("INSERT INTO hl_mirror_meta(key,value) VALUES('active_wallet',?)", (SYNTHETIC,))
        result = self.mirror.cleanup_synthetic_issue115_leader()
        self.assertEqual(result["status"], "CLEANED")
        summary = self.mirror.summary()
        self.assertFalse(any(x["wallet"] == SYNTHETIC for x in summary["leaders"]))
        self.assertFalse(any(x.get("wallet") == SYNTHETIC for x in summary["leader_decisions"]))
        self.assertEqual(summary["active_wallet"], "")

    def test_nonzero_allocation_is_preserved_and_cleanup_fails_closed(self):
        with self.mirror.db() as conn:
            conn.execute("CREATE TABLE hl_deribit_leader_allocations(wallet TEXT NOT NULL,coin TEXT NOT NULL,instrument_name TEXT NOT NULL,side TEXT NOT NULL,target_amount TEXT NOT NULL,source_size TEXT NOT NULL DEFAULT '0',updated_at TEXT NOT NULL,PRIMARY KEY(wallet,coin,instrument_name))")
            conn.execute("INSERT INTO hl_deribit_leader_allocations VALUES(?,?,?,?,?,?,?)",
                (SYNTHETIC, "BTC", "BTC-PERPETUAL", "LONG", "0.001", "0.001", "2026-12-05T00:00:00Z"))
            conn.execute("INSERT INTO hl_mirror_leaders(wallet,label,status,loss_streak,score,updated_at,profile_json) VALUES(?,?,?,?,?,?,?)",
                (SYNTHETIC, "Synthetic Issue-115 Test Leader", "ACTIVE", 0, 95, "2026-12-05T00:00:00Z", "{}"))
        result = self.mirror.cleanup_synthetic_issue115_leader()
        self.assertEqual(result["status"], "SAFE_HOLD")
        self.assertEqual(result["reason"], "SYNTHETIC_LEADER_HAS_NONZERO_DERIBIT_ALLOCATION")
        self.assertIsNotNone(self.mirror._leader_state(SYNTHETIC))

if __name__ == "__main__":
    unittest.main()
