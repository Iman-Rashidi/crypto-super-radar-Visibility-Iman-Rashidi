import unittest

from crypto_super_radar.trader_personality_lab import rank_alpha_opportunity


class AlphaOpportunityRankingTests(unittest.TestCase):
    def test_rank_uses_available_momentum_and_volume_divergence(self):
        result = rank_alpha_opportunity({
            "signal": "LONG", "confidence_score": 70,
            "score_parts": {"momentum_alignment_score": 90, "volume_divergence_score": 80},
        })
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertGreater(result["rank_score"], 70)
        self.assertIn("momentum", result["components"])
        self.assertIn("volume_divergence", result["components"])

    def test_verified_positive_and_negative_history_adjusts_only_after_five_samples(self):
        base = {"signal": "LONG", "confidence_score": 60}
        strong = rank_alpha_opportunity(base, learning_context="VERIFIED_FINAL_SAMPLES=8; WIN_RATE_PCT=75.0")
        weak = rank_alpha_opportunity(base, learning_context="VERIFIED_FINAL_SAMPLES=8; WIN_RATE_PCT=25.0")
        insufficient = rank_alpha_opportunity(base, learning_context="VERIFIED_FINAL_SAMPLES=2; WIN_RATE_PCT=100.0")
        self.assertEqual(strong["learning_adjustment"], 3.0)
        self.assertEqual(weak["learning_adjustment"], -3.0)
        self.assertEqual(insufficient["learning_adjustment"], 0.0)

    def test_missing_market_evidence_does_not_invent_rank(self):
        result = rank_alpha_opportunity({"signal": "NO_TRADE"})
        self.assertEqual(result["status"], "UNAVAILABLE")
        self.assertIsNone(result["rank_score"])

    def test_ranking_does_not_replace_groq_or_risk_authority(self):
        result = rank_alpha_opportunity({"signal": "LONG", "confidence_score": 100})
        self.assertEqual(result["execution_authority"], "RANKING_ONLY_GROQ_AND_RISK_GATES_UNCHANGED")


if __name__ == "__main__":
    unittest.main()
