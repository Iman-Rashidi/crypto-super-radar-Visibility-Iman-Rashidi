import sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from crypto_super_radar.learning_memory import (
    FEATURES, DecisionRecord, LearningLedger, LearningMemoryError, MLP,
    OutcomeRecord, drift_psi, promotion_gate, sequence_rows, train_and_evaluate)

def feats(score=70.0, **kw):
    base = {name: 0.0 for name in FEATURES}
    base.update(rule_score=score, trend_score=20, pullback_score=20,
                trigger_score=15, volume_score=8, rsi=55, adx=30,
                ema_distance_pct=0.5, spread_bps=2, funding_pct=0.01,
                volatility_pct=1.0)
    base.update(kw); return base

def decision(i, motor="motor1", score=70.0):
    return DecisionRecord(
        decision_id=f"d{i}", motor=motor, decided_at=f"2027-01-{(i % 28) + 1:02d}T00:{i % 60:02d}:00+00:00",
        symbol="BTC-USDT", direction="LONG", features=feats(score),
        features_at=f"2027-01-{(i % 28) + 1:02d}T00:{i % 60:02d}:00+00:00",
        colleague_verdicts={"technical": "APPROVE", "risk": "APPROVE", "data": "APPROVE"},
        gate_result="APPROVED")

class LedgerTests(unittest.TestCase):
    def test_append_only_hash_chain_and_motor_separation(self):
        with tempfile.TemporaryDirectory() as td:
            led = LearningLedger(Path(td) / "ledger.jsonl")
            led.record_decision(decision(1, "motor1"))
            led.record_outcome(OutcomeRecord("d1", "2027-02-02T00:00:00+00:00", 12.5, 1.8, fees_usd=0.4))
            led.record_decision(decision(2, "motor2"))
            led.record_outcome(OutcomeRecord("d2", "2027-02-03T00:00:00+00:00", -5.0, -1.0, shadow=True))
            self.assertTrue(led.verify_chain())
            self.assertEqual(len(led.dataset("motor1")), 1)
            self.assertEqual(len(led.dataset("motor2")), 1)
            self.assertEqual(led.dataset("motor1")[0]["label"], 1)

    def test_leakage_guard(self):
        bad = DecisionRecord(decision_id="x", motor="motor1",
            decided_at="2027-01-01T00:00:00+00:00", symbol="BTC-USDT",
            features=feats(), features_at="2027-01-01T01:00:00+00:00")
        with self.assertRaises(LearningMemoryError):
            bad.validate()

    def test_unknown_motor_and_feature_rejected(self):
        with self.assertRaises(LearningMemoryError):
            decision(1, "motor3").validate()
        bad = DecisionRecord(decision_id="x", motor="motor1",
            decided_at="2027-01-01T00:00:00+00:00", symbol="BTC-USDT",
            features={"future_return": 1.0})
        with self.assertRaises(LearningMemoryError):
            bad.validate()

def synthetic_rows(n=400):
    rows = []
    for i in range(n):
        good = i % 2 == 0
        f = feats(score=80 if good else 55, adx=40 if good else 12,
                  rsi=55 if good else 85, spread_bps=1 if good else 9)
        rows.append({"decision_id": f"s{i}",
                     "decided_at": f"2027-{(i // 28) % 12 + 1:02d}-{(i % 28) + 1:02d}T00:00:00+00:00",
                     "x": [f[name] for name in FEATURES],
                     "rule_score": f["rule_score"], "label": 1 if good else 0,
                     "net_pnl_usd": 20.0 if good else -10.0, "shadow": False})
    return rows

class ModelTests(unittest.TestCase):
    def test_mlp_learns_separable_synthetic(self):
        result = train_and_evaluate(synthetic_rows(400))
        self.assertGreater(result["model_auc"], 0.9)
        self.assertEqual(result["train"] + result["validation"] + result["test"], 400)

    def test_insufficient_data_stays_shadow(self):
        result = train_and_evaluate(synthetic_rows(20))
        self.assertFalse(result["promoted"])
        self.assertEqual(result["status"], "SHADOW_ONLY")

    def test_promotion_gate_thresholds_and_rollback(self):
        ok = {"labeled_total": 300, "test": 60, "test_positives": 30,
              "test_negatives": 30, "model_expectancy_usd": 5.0,
              "baseline_expectancy_usd": 1.0, "model_profit_factor": 1.5,
              "baseline_profit_factor": 1.1, "calibration_ece": 0.05}
        self.assertTrue(promotion_gate(ok))
        self.assertFalse(promotion_gate(ok, rollback=True))
        self.assertFalse(promotion_gate({**ok, "labeled_total": 299}))
        self.assertFalse(promotion_gate({**ok, "calibration_ece": 0.2}))

    def test_drift_psi(self):
        self.assertLess(drift_psi([1, 2, 3, 4, 5] * 20, [1, 2, 3, 4, 5] * 20), 0.01)
        self.assertGreater(drift_psi([1, 2, 3, 4, 5] * 20, [50] * 100), 0.25)

    def test_deep_architecture_and_sequence(self):
        model = MLP()
        self.assertEqual(model.hidden, (24, 12, 6))
        self.assertEqual(len(model.weights), 4)  # 3 hidden + output
        seq = sequence_rows(synthetic_rows(50), window=4)
        self.assertEqual(len(seq), 47)
        self.assertEqual(len(seq[0]["x"]), 4 * len(FEATURES))
        temporal = MLP(n_in=4 * len(FEATURES), hidden=(16, 8))
        temporal.fit(seq[:40], epochs=5)
        self.assertTrue(0.0 <= temporal.predict(seq[-1]["x"]) <= 1.0)

if __name__ == "__main__":
    unittest.main()
