import unittest

from crypto_super_radar.challenge1_v2_autopilot import rank_alpha_symbol_order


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


if __name__ == "__main__":
    unittest.main()
