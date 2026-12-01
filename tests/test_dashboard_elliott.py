from __future__ import annotations

import unittest
from datetime import datetime, timezone

import pandas as pd

from crypto_super_radar.dashboard_elliott import (
    SYMBOLS, TIMEFRAMES, analyze_waves, build_figure, build_report,
    fetch_candles, normalize_symbol,
)


class FakeResponse:
    def __init__(self, rows):
        self._rows = rows
    def raise_for_status(self):
        return None
    def json(self):
        return self._rows


class FakeSession:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []
    def get(self, url, *, params, timeout):
        self.calls.append((url, params, timeout))
        return FakeResponse(self.rows)


def candle_rows(count=80):
    rows = []
    base = 1_700_000_000_000
    for i in range(count):
        close = 100.0 + i * 0.3
        open_price = close - 0.1
        high = close + 0.5
        low = close - 0.5
        rows.append([
            base + i * 3_600_000, str(open_price), str(high), str(low), str(close),
            "1000", base + (i + 1) * 3_600_000 - 1, "100000", 100, "500", "50000", "0"
        ])
    return rows


class ElliottDashboardTests(unittest.TestCase):
    def test_core_markets_and_timeframes_are_available(self):
        self.assertEqual(SYMBOLS, ("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "LINK-USDT"))
        self.assertEqual(set(TIMEFRAMES), {"15m", "1H", "4H", "1D"})

    def test_custom_symbol_normalization(self):
        self.assertEqual(normalize_symbol("BTC-USDT"), "BTCUSDT")
        self.assertEqual(normalize_symbol("BTC-USDT", "ada/usdt"), "ADAUSDT")
        with self.assertRaises(ValueError):
            normalize_symbol("BTC-USDT", "BTC-EUR")

    def test_fetch_candles_uses_selected_market_and_timeframe(self):
        session = FakeSession(candle_rows())
        frame = fetch_candles("ETH-USDT", "4H", session=session)
        self.assertEqual(len(frame), 80)
        self.assertEqual(list(frame.columns), ["open", "high", "low", "close", "volume"])
        self.assertEqual(session.calls[0][1]["symbol"], "ETHUSDT")
        self.assertEqual(session.calls[0][1]["interval"], "4h")
        self.assertEqual(session.calls[0][2], 15)

    def test_analysis_figure_and_persian_report_are_read_only_artifacts(self):
        session = FakeSession(candle_rows())
        frame = fetch_candles("BTC-USDT", "1H", session=session)
        analysis = analyze_waves(frame, "1H")
        figure = build_figure(frame, "BTCUSDT", "1H", analysis)
        report = build_report("BTCUSDT", "1H", frame, analysis)
        self.assertGreaterEqual(len(figure.data), 1)
        self.assertIn("گزارش موج الیوت", report)
        self.assertIn("USDT", report)
        self.assertIn("سیگنال خرید/فروش", report)

    def test_invalid_or_incomplete_candles_fail_closed(self):
        with self.assertRaises(ValueError):
            fetch_candles("BTC-USDT", "1H", session=FakeSession(candle_rows(10)))
        with self.assertRaises(ValueError):
            fetch_candles("BTC-USDT", "2H", session=FakeSession(candle_rows()))


if __name__ == "__main__":
    unittest.main()
