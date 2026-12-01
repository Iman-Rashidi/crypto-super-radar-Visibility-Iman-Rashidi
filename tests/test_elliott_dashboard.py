"""Offline tests for the read-only Elliott chart and wave-analysis module."""
import unittest
from pathlib import Path

import pandas as pd

from crypto_super_radar import dashboard_elliott as elliott


class ElliottDashboardTests(unittest.TestCase):
    def frame(self):
        index = pd.date_range("2026-01-01", periods=80, freq="h", tz="UTC")
        close = [100 + i * 0.2 for i in range(80)]
        return pd.DataFrame({
            "open": close,
            "high": [x + 1 for x in close],
            "low": [x - 1 for x in close],
            "close": close,
            "volume": [1000.0] * len(close),
        }, index=index)

    def test_normalizes_core_and_custom_usdt_symbols(self):
        self.assertEqual(elliott.normalize_symbol("BTC-USDT"), "BTCUSDT")
        self.assertEqual(elliott.normalize_symbol("BTC-USDT", "ADA/USDT"), "ADAUSDT")
        with self.assertRaises(ValueError):
            elliott.normalize_symbol("BTC-EUR")

    def test_wave_analysis_and_plotly_chart_are_read_only_artifacts(self):
        frame = self.frame()
        analysis = elliott.analyze_waves(frame, "1H")
        self.assertIn("pivots", analysis)
        self.assertIn("fib", analysis)
        figure = elliott.build_figure(frame, "BTCUSDT", "1H", analysis)
        self.assertGreaterEqual(len(figure.data), 1)
        report = elliott.build_report("BTCUSDT", "1H", frame, analysis)
        self.assertIn("گزارش موج الیوت", report)
        self.assertIn("نه احتمال آماری", report)

    def test_all_requested_timeframes_are_available(self):
        self.assertEqual(set(elliott.TIMEFRAMES), {"15m", "1H", "4H", "1D"})
        self.assertTrue(all(x in elliott.SYMBOLS for x in ("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "LINK-USDT")))

    def test_root_app_registers_the_chart_tab_without_trading_imports(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "app.py").read_text(encoding="utf-8")
        self.assertIn("render_elliott_tab()", source)
        self.assertNotIn("BloFinDemoClient", source)
        self.assertNotIn("submit_order", source)


if __name__ == "__main__":
    unittest.main()
