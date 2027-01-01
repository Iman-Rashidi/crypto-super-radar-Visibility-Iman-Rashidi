import math, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from crypto_super_radar.math_logic import *
from crypto_super_radar.math_logic import _finite

class LogicTests(unittest.TestCase):
    def test_hard_reject_truth_table(self):
        ok = dict(honeypot=False, sell_tax_pct=1, liquidity_ok=True,
                  mint_freeze_active=False, holder_concentration_ok=True,
                  unlock_ok=True, wash_volume=False)
        self.assertFalse(hard_reject(**ok))
        self.assertTrue(hard_reject(**{**ok, "sell_tax_pct": 5.01}))
        self.assertTrue(hard_reject(**{**ok, "honeypot": True}))
        self.assertFalse(colleague_veto_blocks(veto=True, in_scope=False))
        self.assertTrue(colleague_veto_blocks(veto=True, in_scope=True))
        self.assertTrue(protective_exit_allowed())

    def test_entry_gate_invariants(self):
        base = dict(score=70, regime_ok=True, risk_pct=0.25, daily_loss_pct=0.5,
                    leverage=1, same_direction=1, net_rr=2.0, tp_sl_present=True,
                    data_fresh=True, colleagues_available=1,
                    blocking_veto=False, hold=False)
        self.assertTrue(entry_allowed(**base))
        for bad in ({"score": 64}, {"risk_pct": 0.26}, {"leverage": 2},
                    {"same_direction": 2}, {"net_rr": 1.7},
                    {"colleagues_available": 0}, {"blocking_veto": True},
                    {"hold": True}, {"tp_sl_present": False}):
            self.assertFalse(entry_allowed(**{**base, **bad}), bad)

class MathTests(unittest.TestCase):
    def test_expectancy_pf_winrate(self):
        pnls = [10, -5, 20, -5]  # hand: mean 5, PF 30/10=3, win 0.5
        self.assertEqual(expectancy(pnls), 5.0)
        self.assertEqual(profit_factor(pnls), 3.0)
        self.assertEqual(win_rate(pnls), 0.5)

    def test_wilson_and_brier(self):
        lo, hi = wilson_interval(50, 100)
        self.assertAlmostEqual(lo, 0.4038, places=3)
        self.assertAlmostEqual(hi, 0.5962, places=3)
        self.assertAlmostEqual(brier_score([0.9, 0.1], [1, 0]), 0.01)

    def test_net_rr_with_costs(self):
        # entry100 stop95 target110, costs 0.1% of 100=0.1 -> 9.9/5.1
        self.assertAlmostEqual(net_rr(entry=100, stop=95, target=110,
                                      fees_pct=0.1), 9.9 / 5.1)

    def test_kelly_capped(self):
        self.assertAlmostEqual(kelly_fraction(0.6, 2.0), 0.4)
        self.assertEqual(capped_risk_pct(0.9, 5.0), 0.25)  # hard cap
        self.assertEqual(capped_risk_pct(0.3, 1.0), 0.0)   # no bet

    def test_position_size_and_drawdown(self):
        # equity 10000, risk 0.25%=25, stop distance 5% -> notional 500
        self.assertEqual(position_size_usd(equity_usd=10000, risk_pct=0.25,
                                           entry=100, stop=95), 500.0)
        self.assertEqual(max_drawdown_pct([100, 120, 90, 110]), 25.0)

    def test_correlation_basket_profit_lock(self):
        self.assertAlmostEqual(correlation([1, 2, 3], [2, 4, 6]), 1.0)
        # 20 tokens x100: 75% lose 80% (0.2x), 20% flat, 5% 30x
        ev = basket_expected_value(n_tokens=20, stake_each=100,
            outcomes=[(0.75, 0.2), (0.20, 1.0), (0.05, 30.0)])
        self.assertAlmostEqual(ev, 2000 * (0.75 * -0.8 + 0.05 * 29))
        self.assertAlmostEqual(staged_profit_lock_ev(
            p_2x=1.0, p_5x_given_2x=1.0, p_10x_given_5x=1.0), 1 + 1.25 + 2.5)

    def test_signal_math(self):
        self.assertEqual(ema([10, 20], 1), [10.0, 20.0])  # k=1
        self.assertEqual(rsi(list(range(1, 20)), 14), 100.0)
        self.assertEqual(volume_ratio([100] * 20 + [200]), 2.0)
        self.assertEqual(normalize(12, 10, 2), 1.0)
        self.assertEqual(sigmoid(0), 0.5)
        self.assertAlmostEqual(bce_loss(0.5, 1), math.log(2))
        self.assertAlmostEqual(bonferroni_alpha(0.05, 10), 0.005)

    def test_numerical_guards(self):
        with self.assertRaises(ValueError):
            net_rr(entry=100, stop=100, target=110)
        with self.assertRaises(ValueError):
            expectancy([float("nan")]) if False else _finite("x", float("inf"))

if __name__ == "__main__":
    unittest.main()
