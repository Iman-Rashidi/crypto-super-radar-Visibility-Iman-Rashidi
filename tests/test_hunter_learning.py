import sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from crypto_super_radar.hunter_learning import (
    HUNTER_FEATURES, HunterDeepModel, hunter_dataset, hunter_promotion_gate,
    train_and_evaluate_hunter)
from crypto_super_radar.learning_memory import LearningLedger

def snapshot(score=80.0):
    base = {name: 1.0 for name in HUNTER_FEATURES}
    base.update(hunter_score=score, safety_score=22, liquidity_usd_log=13,
                market_cap_usd_log=17, fdv_ratio=1.5, unlock_30d_pct=1,
                top10_holder_pct=30, volume_mcap_ratio=0.1,
                whale_net_flow_pct=2, chart_base_score=8, catalyst_score=7,
                analyzer_score=80, age_days_log=3, sell_tax_pct=1)
    return {"chain": "base", "contract": "0xabc", **base}

class HunterTests(unittest.TestCase):
    def test_hard_reject_cannot_be_overridden(self):
        out = HunterDeepModel(seeds=(42,)).predict(snapshot(99), hard_rejected=True)
        self.assertEqual(out["verdict"], "REJECT_HARD")
        self.assertFalse(out["model_may_override"])
        self.assertIsNone(out["probabilities"])

    def test_separate_ledger_dataset_and_insufficient(self):
        with tempfile.TemporaryDirectory() as td:
            led = LearningLedger(Path(td) / "hunter.jsonl")
            led._append("decision", {"decision_id": "h1", "motor": "hunter",
                "decided_at": "2027-01-01T00:00:00+00:00", "snapshot": snapshot()})
            led._append("outcome", {"decision_id": "h1",
                "closed_at": "2027-02-01T00:00:00+00:00",
                "milestones_reached": [2], "net_pnl_usd": 50.0,
                "max_drawdown_pct": -20.0})
            rows = hunter_dataset(led)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["labels"], {2: 1, 5: 0, 10: 0})
            result = train_and_evaluate_hunter(rows)
            self.assertFalse(result["promoted"])
            self.assertEqual(result["status"], "SHADOW_ONLY")

    def test_promotion_gate(self):
        ok = {"resolved_total": 200, "test": 40, "test_positives": 15,
              "test_negatives": 25, "model_auc_2x": 0.7,
              "baseline_auc_2x": 0.6, "calibration_ece_2x": 0.05}
        self.assertTrue(hunter_promotion_gate(ok))
        self.assertFalse(hunter_promotion_gate(ok, rollback=True))
        self.assertFalse(hunter_promotion_gate({**ok, "resolved_total": 199}))

if __name__ == "__main__":
    unittest.main()
