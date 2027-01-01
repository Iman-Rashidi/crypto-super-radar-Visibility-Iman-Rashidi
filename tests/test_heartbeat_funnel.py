import unittest
from datetime import datetime, timedelta, timezone

from crypto_super_radar.heartbeat_funnel import (
    ai_call_allowed, cycle_idempotency_key, decision_funnel,
    heartbeat_status, telegram_worthy,
)

NOW = datetime(2027, 1, 1, 5, 37, tzinfo=timezone.utc)


class HeartbeatFunnelTests(unittest.TestCase):
    def test_missing_heartbeat_is_stale_not_idle(self):
        self.assertEqual(heartbeat_status(None, now=NOW)["status"], "STALE")

    def test_fresh_and_stale_boundary(self):
        self.assertEqual(heartbeat_status(NOW - timedelta(minutes=44), now=NOW)["status"], "FRESH")
        self.assertEqual(heartbeat_status(NOW - timedelta(minutes=46), now=NOW)["status"], "STALE")

    def test_idempotency_key_stable_and_symbol_scoped(self):
        a = cycle_idempotency_key("motor1", "BTC-USDT", NOW)
        self.assertEqual(a, cycle_idempotency_key("motor1", "btc-usdt", NOW))
        self.assertNotEqual(a, cycle_idempotency_key("motor1", "ETH-USDT", NOW))
        self.assertNotEqual(a, cycle_idempotency_key("motor2", "BTC-USDT", NOW))

    def test_funnel_clamps_impossible_counts(self):
        f = decision_funnel({"scanned": 5, "directional": 3, "gate_approved": 9,
                             "order_submitted": 2, "filled": 7})
        self.assertEqual(f, {"scanned": 5, "directional": 3, "gate_approved": 3,
                             "order_submitted": 2, "filled": 2, "no_trade": 3})

    def test_telegram_only_on_trade_error_stale(self):
        self.assertFalse(telegram_worthy("SCAN_DONE"))
        self.assertTrue(telegram_worthy("ORDER_FILLED"))
        self.assertTrue(telegram_worthy("CYCLE_ERROR"))
        self.assertFalse(telegram_worthy("HEARTBEAT_STALE", heartbeat_age_seconds=600))
        self.assertTrue(telegram_worthy("HEARTBEAT_STALE", heartbeat_age_seconds=3600))

    def test_ai_only_after_deterministic_pass_and_under_cap(self):
        self.assertFalse(ai_call_allowed(False, calls_today=0, daily_cap=20))
        self.assertTrue(ai_call_allowed(True, calls_today=3, daily_cap=20))
        self.assertFalse(ai_call_allowed(True, calls_today=20, daily_cap=20))


if __name__ == "__main__":
    unittest.main()
