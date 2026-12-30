import sqlite3
import unittest
from unittest.mock import patch

from crypto_super_radar.challenge1_v2_autopilot import SYMBOLS, rank_alpha_symbol_order, run_cycle
from crypto_super_radar import challenge1_v2_orchestration


class AlphaSymbolPriorityTests(unittest.TestCase):
    def test_symbols_are_sorted_by_descending_alpha_rank(self):
        ordered, ranks = rank_alpha_symbol_order(
            ("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "LINK-USDT"),
            {
                "BTC-USDT": {"signal": "LONG", "confidence_score": 61},
                "ETH-USDT": {"signal": "LONG", "confidence_score": 91},
                "SOL-USDT": {"signal": "SHORT", "confidence_score": 76},
                "XRP-USDT": {"signal": "LONG", "confidence_score": 48},
                "LINK-USDT": {"signal": "NO_TRADE"},
            },
        )
        self.assertEqual(ordered, ("ETH-USDT", "SOL-USDT", "BTC-USDT", "XRP-USDT", "LINK-USDT"))
        self.assertGreater(ranks["ETH-USDT"]["rank_score"], ranks["BTC-USDT"]["rank_score"])
        self.assertEqual(ranks["LINK-USDT"]["status"], "UNAVAILABLE")

    def test_ties_keep_original_symbol_order_and_missing_scores_go_last(self):
        ordered, _ = rank_alpha_symbol_order(
            ("BTC-USDT", "ETH-USDT", "SOL-USDT"),
            {
                "BTC-USDT": {"signal": "LONG", "confidence_score": 60},
                "ETH-USDT": {"signal": "LONG", "confidence_score": 60},
                "SOL-USDT": {"signal": "NO_TRADE"},
            },
        )
        self.assertEqual(ordered, ("BTC-USDT", "ETH-USDT", "SOL-USDT"))

    def test_verified_learning_context_is_used_before_groq_review(self):
        ordered, ranks = rank_alpha_symbol_order(
            ("BTC-USDT", "ETH-USDT"),
            {
                "BTC-USDT": {"signal": "LONG", "confidence_score": 60},
                "ETH-USDT": {"signal": "LONG", "confidence_score": 60},
            },
            learning_context_by_symbol={
                "BTC-USDT": "VERIFIED_FINAL_SAMPLES=8; WIN_RATE_PCT=25.0",
                "ETH-USDT": "VERIFIED_FINAL_SAMPLES=8; WIN_RATE_PCT=75.0",
            },
        )
        self.assertEqual(ordered, ("ETH-USDT", "BTC-USDT"))
        self.assertEqual(ranks["ETH-USDT"]["learning_adjustment"], 3.0)


    def test_run_cycle_scans_all_symbols_then_calls_groq_in_ranked_order(self):
        scores = {
            "BTC-USDT": 61, "ETH-USDT": 91, "SOL-USDT": 76,
            "XRP-USDT": 48, "LINK-USDT": 55,
        }
        scanned = []
        reviewed = []

        def fake_analyzer(client, symbol, *, defer_groq_review=False):
            self.assertTrue(defer_groq_review)
            scanned.append(symbol)
            return {
                "instrument_id": symbol, "signal": "LONG",
                "confidence_score": scores[symbol], "status": "ANALYSIS_READY",
            }

        def fake_groq_review(record, **kwargs):
            reviewed.append(record["instrument_id"])
            return {
                **record,
                "ai_review": {"status": "APPROVE"},
                "ai_consensus": {
                    "status": "APPROVED_BY_GROQ",
                    "single_reviewer_approval": True,
                    "reviewer_id": "groq",
                },
            }

        db = sqlite3.connect(":memory:")
        try:
            with patch.object(
                challenge1_v2_orchestration,
                "analyze_challenge1_v2_market",
                side_effect=fake_analyzer,
            ), patch.object(
                challenge1_v2_orchestration,
                "apply_challenge1_v2_groq_review",
                side_effect=fake_groq_review,
            ):
                payload = run_cycle(object(), db, environ={})
            expected = ("ETH-USDT", "SOL-USDT", "BTC-USDT", "LINK-USDT", "XRP-USDT")
            self.assertEqual(tuple(scanned), SYMBOLS)
            self.assertEqual(tuple(reviewed), expected)
            self.assertEqual(tuple(payload["symbol_priority_order"]), expected)
            self.assertFalse(payload["orders_submitted"])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
