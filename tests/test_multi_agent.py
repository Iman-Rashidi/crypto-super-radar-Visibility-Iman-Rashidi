import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from multi_agent import analyse  # noqa: E402


def candles(trend=0.001, n=220, vol=10000.0, wiggle=0.0005):
    out, price = [], 100.0
    for i in range(n):
        price *= (1 + trend + (wiggle if i % 2 else -wiggle))
        out.append({"open": price, "high": price * 1.001, "low": price * 0.999,
                    "close": price, "volume": vol})
    return out


class MultiAgentTest(unittest.TestCase):
    def test_uptrend_can_go_long(self):
        r = analyse(candles(trend=0.0012))
        self.assertIn(r["decision"], ("LONG", "NO_TRADE"))
        self.assertGreater(r["consensus"], 0)
        self.assertEqual(set(r["agents"]),
                         {"technical", "news_trend", "sentiment", "fundamental_liquidity"})

    def test_downtrend_not_long(self):
        r = analyse(candles(trend=-0.0012))
        self.assertNotEqual(r["decision"], "LONG")
        self.assertLess(r["consensus"], 0)

    def test_flat_market_no_trade(self):
        r = analyse(candles(trend=0.0, wiggle=0.0002))
        self.assertEqual(r["decision"], "NO_TRADE")

    def test_thin_liquidity_veto(self):
        r = analyse(candles(trend=0.0012, vol=1.0))
        self.assertFalse(r["risk_approved"])
        self.assertEqual(r["decision"], "NO_TRADE")

    def test_debate_present(self):
        r = analyse(candles(trend=0.0012))
        self.assertIn("bullish", r["debate"])
        self.assertIn("bearish", r["debate"])


if __name__ == "__main__":
    unittest.main()
