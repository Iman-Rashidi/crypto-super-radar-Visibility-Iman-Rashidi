import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from independent_radar.signal_validation import SignalValidator


class SignalValidatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.validator = SignalValidator(os.path.join(self.temp.name, "independent.db"))

    def tearDown(self):
        self.temp.cleanup()

    def row(self, status="STRONG_SETUP", price=100.0, address="TokenAddress123"):
        return {
            "chain_id": "solana", "token_address": address, "token_symbol": "TEST",
            "token_name": "Test Token", "price_usd": price, "status": status,
            "source": "AUTO_DISCOVERY",
        }

    def test_only_directional_statuses_create_research_hypotheses(self):
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        result = self.validator.record_discoveries([
            self.row("QUALIFIED_RESEARCH", address="QualifiedToken123"),
            self.row("WATCH", address="WatchToken123"),
            self.row("EARLY_SIGNAL", address="BullToken123"),
        ], observed_at=now)
        self.assertEqual(result["signals_created"], 1)
        signals = self.validator.get_recent_signals()
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0]["signal_type"], "BULLISH_RESEARCH")
        self.assertEqual(signals[0]["expected_direction"], 1)

    def test_duplicate_status_is_not_reissued_within_36_hours(self):
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        first = self.validator.record_discoveries([self.row()], observed_at=now)
        second = self.validator.record_discoveries(
            [self.row(price=101)], observed_at=now + timedelta(minutes=10)
        )
        self.assertEqual(first["signals_created"], 1)
        self.assertEqual(second["signals_created"], 0)
        self.assertEqual(len(self.validator.get_recent_signals()), 1)

    def test_forward_returns_are_resolved_at_1h_4h_and_24h(self):
        start = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
        self.validator.record_discoveries([self.row(price=100)], observed_at=start)
        self.validator.record_discoveries(
            [self.row(price=103)], observed_at=start + timedelta(hours=1, minutes=5)
        )
        self.validator.record_discoveries(
            [self.row(price=99)], observed_at=start + timedelta(hours=4, minutes=5)
        )
        self.validator.record_discoveries(
            [self.row(price=102)], observed_at=start + timedelta(hours=24, minutes=5)
        )
        signal = self.validator.get_recent_signals()[0]
        outcomes = {item["horizon_hours"]: item for item in signal["outcomes"]}
        self.assertEqual(set(outcomes), {1, 4, 24})
        self.assertAlmostEqual(outcomes[1]["net_directional_return_pct"], 2.0, places=6)
        self.assertEqual(outcomes[1]["direction_correct"], 1)
        self.assertAlmostEqual(outcomes[4]["net_directional_return_pct"], -2.0, places=6)
        self.assertEqual(outcomes[4]["direction_correct"], 0)
        self.assertAlmostEqual(outcomes[24]["net_directional_return_pct"], 1.0, places=6)
        stats = {item["horizon_hours"]: item for item in self.validator.get_stats()}
        self.assertEqual(stats[1]["validated"], 1)
        self.assertEqual(stats[4]["wins"], 0)
        self.assertEqual(stats[24]["pending"], 0)

    def test_bearish_risk_is_evaluated_as_directional_risk_not_short_execution(self):
        start = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
        self.validator.record_discoveries(
            [self.row("POSSIBLE_DUMP", price=100)], observed_at=start
        )
        self.validator.record_discoveries(
            [self.row("POSSIBLE_DUMP", price=90)],
            observed_at=start + timedelta(hours=1, minutes=5),
        )
        signal = self.validator.get_recent_signals()[0]
        self.assertEqual(signal["signal_type"], "BEARISH_RISK")
        outcome = signal["outcomes"][0]
        self.assertEqual(outcome["direction_correct"], 1)
        self.assertAlmostEqual(outcome["net_directional_return_pct"], 9.0, places=6)

    def test_missing_snapshots_become_data_gap_not_win_or_loss(self):
        start = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
        self.validator.record_discoveries([self.row()], observed_at=start)
        result = self.validator.evaluate_due(now=start + timedelta(hours=3, minutes=1))
        self.assertEqual(result["data_gaps"], 1)
        signal = self.validator.get_recent_signals()[0]
        self.assertEqual(signal["outcomes"][0]["status"], "DATA_GAP")
        stats = self.validator.get_stats()[0]
        self.assertEqual(stats["validated"], 0)
        self.assertEqual(stats["data_gaps"], 1)

    def test_invalid_prices_are_not_recorded_as_signals_or_observations(self):
        now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        result = self.validator.record_discoveries([
            self.row(price=0), self.row(price=float("nan"), address="NanToken123"),
            self.row(price=None, address="NullToken123"),
        ], observed_at=now)
        self.assertEqual(result["observations_added"], 0)
        self.assertEqual(result["signals_created"], 0)
        self.assertEqual(self.validator.get_recent_signals(), [])

    def test_pending_assets_remain_sampled_until_all_horizons_resolve(self):
        start = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
        self.validator.record_discoveries([self.row(price=100)], observed_at=start)
        pending = self.validator.get_pending_assets(now=start + timedelta(minutes=10))
        self.assertEqual(pending, [{"chain_id": "solana", "token_address": "TokenAddress123"}])

        self.validator.record_discoveries(
            [self.row(price=102)],
            observed_at=start + timedelta(hours=1, minutes=5),
        )
        pending = self.validator.get_pending_assets(now=start + timedelta(hours=2))
        self.assertEqual(len(pending), 1)

        self.validator.evaluate_due(now=start + timedelta(hours=37))
        pending = self.validator.get_pending_assets(now=start + timedelta(hours=37))
        self.assertEqual(pending, [])

    def test_pending_asset_queue_rotates_to_newer_near_due_assets(self):
        start = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
        rows = [
            self.row(price=100, address=f"TokenAddress{i:02d}")
            for i in range(45)
        ]
        self.validator.record_discoveries(rows, observed_at=start)
        first_batch = self.validator.get_pending_assets(limit=40, now=start + timedelta(minutes=10))
        self.assertEqual(len(first_batch), 40)

        sampled = [
            self.row(price=101, address=item["token_address"])
            for item in first_batch
        ]
        self.validator.record_discoveries(
            sampled, observed_at=start + timedelta(hours=1, minutes=5)
        )
        next_batch = self.validator.get_pending_assets(limit=40, now=start + timedelta(hours=1, minutes=10))
        next_addresses = [item["token_address"] for item in next_batch]
        self.assertEqual(next_addresses[:5], [f"TokenAddress{i:02d}" for i in range(40, 45)])
        self.assertEqual(len(next_batch), 40)

    def test_dashboard_discloses_cost_assumption_and_no_tp_sl_simulation(self):
        page = self.validator.dashboard_html()
        self.assertIn("TP/SL", page)
        self.assertIn("1.00%", page)
        self.assertIn("هزینه رفت‌وبرگشت فرضی", page)


if __name__ == "__main__":
    unittest.main()
