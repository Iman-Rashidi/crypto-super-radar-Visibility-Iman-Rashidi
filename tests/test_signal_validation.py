import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from independent_radar.signal_validation import SignalValidator


class SignalValidationJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp.name, "journal.sqlite")
        self.validator = SignalValidator(self.db_path)

    def tearDown(self):
        self.temp.cleanup()

    def row(self, **overrides):
        result = {
            "chain_id": "solana",
            "token_address": "MintAddress123",
            "token_symbol": "RAD",
            "token_name": "Radar Token",
            "status": "EARLY_SIGNAL",
            "price_usd": 0.125,
            "source": "DEXSCREENER",
            "source_timestamp": "2026-12-01T10:00:00+00:00",
            "score": 78,
            "liquidity_usd": 125000,
            "volume_24h_usd": 300000,
            "change_1h_pct": 3.2,
            "risk_flags": ["LOW_HOLDER_COVERAGE"],
        }
        result.update(overrides)
        return result

    def test_records_source_timestamp_prediction_version_and_evidence(self):
        issued = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        result = self.validator.record_discoveries([self.row()], observed_at=issued)
        self.assertEqual(result, {"observations_added": 1, "signals_created": 1})

        signal = self.validator.get_recent_signals(1)[0]
        self.assertEqual(signal["source"], "DEXSCREENER")
        self.assertEqual(signal["source_timestamp"], "2026-12-01T10:00:00+00:00")
        self.assertEqual(signal["prediction_version"], "directional-v1")
        evidence = json.loads(signal["evidence_json"])
        self.assertEqual(evidence["score"], 78)
        self.assertEqual(evidence["risk_flags"], ["LOW_HOLDER_COVERAGE"])

        with sqlite3.connect(self.db_path) as db:
            observation = db.execute(
                "SELECT source,source_timestamp,evidence_json FROM ir_signal_validation_observations"
            ).fetchone()
        self.assertEqual(observation[0], "DEXSCREENER")
        self.assertEqual(observation[1], "2026-12-01T10:00:00+00:00")
        self.assertEqual(json.loads(observation[2])["price_usd"], 0.125)

    def test_keeps_each_snapshot_but_deduplicates_same_signal_within_36_hours(self):
        start = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        first = self.validator.record_discoveries([self.row()], observed_at=start)
        second = self.validator.record_discoveries(
            [self.row(price_usd=0.13)], observed_at=start + timedelta(minutes=10)
        )
        self.assertEqual(first["signals_created"], 1)
        self.assertEqual(second["signals_created"], 0)
        with sqlite3.connect(self.db_path) as db:
            observation_count = db.execute(
                "SELECT COUNT(*) FROM ir_signal_validation_observations"
            ).fetchone()[0]
            signal_count = db.execute(
                "SELECT COUNT(*) FROM ir_signal_validation_signals"
            ).fetchone()[0]
        self.assertEqual(observation_count, 2)
        self.assertEqual(signal_count, 1)

    def test_resolves_one_hour_outcome_from_later_observation(self):
        start = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        self.validator.record_discoveries([self.row()], observed_at=start)
        later = self.row(
            status="WATCH",
            price_usd=0.1375,
            source="DEXSCREENER",
            source_timestamp="2026-12-01T11:05:00+00:00",
        )
        self.validator.record_discoveries([later], observed_at=start + timedelta(hours=1, minutes=5))
        signal = self.validator.get_recent_signals(1)[0]
        one_hour = next(item for item in signal["outcomes"] if item["horizon_hours"] == 1)
        self.assertEqual(one_hour["status"], "VALIDATED")
        self.assertEqual(one_hour["direction_correct"], 1)
        self.assertAlmostEqual(one_hour["gross_return_pct"], 10.0, places=6)

    def test_dashboard_displays_source_provenance(self):
        issued = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        self.validator.record_discoveries([self.row()], observed_at=issued)
        dashboard = self.validator.dashboard_html()
        self.assertIn("DEXSCREENER", dashboard)
        self.assertIn("2026-12-01T10:00:00+00:00", dashboard)
        self.assertIn("<th>منبع داده</th>", dashboard)
        self.assertIn("<th>زمان منبع UTC</th>", dashboard)

    def test_additive_migration_preserves_legacy_tables(self):
        legacy_path = os.path.join(self.temp.name, "legacy.sqlite")
        with sqlite3.connect(legacy_path) as db:
            db.execute("""CREATE TABLE ir_signal_validation_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chain_id TEXT NOT NULL,
                token_address TEXT NOT NULL, token_symbol TEXT, token_name TEXT,
                signal_type TEXT NOT NULL, expected_direction INTEGER NOT NULL,
                source_status TEXT NOT NULL, entry_price REAL NOT NULL,
                issued_at TEXT NOT NULL, source TEXT NOT NULL
            )""")
            db.execute("""CREATE TABLE ir_signal_validation_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chain_id TEXT NOT NULL,
                token_address TEXT NOT NULL, price REAL NOT NULL,
                observed_at TEXT NOT NULL,
                UNIQUE(chain_id,token_address,observed_at)
            )""")
            db.execute("""INSERT INTO ir_signal_validation_signals
                (chain_id,token_address,signal_type,expected_direction,source_status,
                 entry_price,issued_at,source)
                VALUES('solana','MintAddress123','BULLISH_RESEARCH',1,'EARLY_SIGNAL',
                       0.1,'2026-12-01T10:00:00+00:00','OLD_SOURCE')""")
        SignalValidator(legacy_path)
        with sqlite3.connect(legacy_path) as db:
            signal_columns = {row[1] for row in db.execute(
                "PRAGMA table_info(ir_signal_validation_signals)"
            )}
            observation_columns = {row[1] for row in db.execute(
                "PRAGMA table_info(ir_signal_validation_observations)"
            )}
            old_source = db.execute(
                "SELECT source FROM ir_signal_validation_signals"
            ).fetchone()[0]
        self.assertTrue({"source_timestamp", "evidence_json", "prediction_version"} <= signal_columns)
        self.assertTrue({"source", "source_timestamp", "evidence_json"} <= observation_columns)
        self.assertEqual(old_source, "OLD_SOURCE")


if __name__ == "__main__":
    unittest.main()
