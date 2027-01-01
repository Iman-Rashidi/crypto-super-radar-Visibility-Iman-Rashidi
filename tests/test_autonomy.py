import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from crypto_super_radar.autonomy import autonomous_decision, operating_mode

BASE = dict(kill_switch=False, score=75, regime_ok=True, risk_pct=0.25,
            daily_loss_pct=0.2, leverage=1, same_direction=0, net_rr=2.0,
            tp_sl_present=True, data_fresh=True, data_quality_ok=True,
            blocking_veto=False, data_error=False, ambiguous_state=False,
            stale_lock_unresolved=False, internal_model_promoted=True,
            internal_model_probability=0.8)

class AutonomyTests(unittest.TestCase):
    def test_modes(self):
        self.assertEqual(operating_mode(3), "FULL")
        self.assertEqual(operating_mode(1), "DEGRADED")
        self.assertEqual(operating_mode(0), "AUTONOMOUS")

    def test_autonomous_entry_only_strict(self):
        out = autonomous_decision(colleagues_available=0, **BASE)
        self.assertTrue(out["entry"]); self.assertTrue(out["scan"])
        self.assertTrue(out["learn"]); self.assertTrue(out["protective_exit"])

    def test_autonomous_failures_record_reason(self):
        cases = [
            ({"internal_model_promoted": False}, "NO_TRADE_INTERNAL_MODEL_NOT_PROMOTED"),
            ({"data_quality_ok": False}, "NO_TRADE_DATA_QUALITY"),
            ({"internal_model_probability": 0.4}, "NO_TRADE_INTERNAL_MODEL_PROBABILITY"),
            ({"score": 50}, "NO_TRADE_DETERMINISTIC_GATES"),
            ({"kill_switch": True}, "KILL_SWITCH"),
        ]
        for override, reason in cases:
            out = autonomous_decision(colleagues_available=0, **{**BASE, **override})
            self.assertFalse(out["entry"], override)
            self.assertEqual(out["reason"], reason)
            self.assertTrue(out["protective_exit"])  # exits never blocked

    def test_degraded_one_colleague(self):
        out = autonomous_decision(colleagues_available=1,
                                  **{**BASE, "internal_model_promoted": False})
        self.assertEqual(out["mode"], "DEGRADED")
        self.assertTrue(out["entry"])

if __name__ == "__main__":
    unittest.main()
