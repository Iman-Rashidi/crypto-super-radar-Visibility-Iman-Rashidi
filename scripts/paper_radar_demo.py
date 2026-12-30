#!/usr/bin/env python3
"""Deterministic synthetic demo of the paper radar. No network, no keys.

Usage: python3 scripts/paper_radar_demo.py
Prints radar ranking + a walk-forward backtest on synthetic candles.
This never places a real order and is not financial advice.
"""
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crypto_super_radar.paper_radar import Candle, backtest, scan_radar


def synthetic(start: float, step: float, n: int = 180) -> list[Candle]:
    candles, price = [], start
    for i in range(n):
        price = max(1.0, price + step + math.sin(i / 6) * start * 0.002)
        candles.append(Candle(i, price * 0.999, price * 1.004, price * 0.996, price, 1000 + i * 8))
    return candles


def main() -> None:
    markets = {
        "BTCUSDT": synthetic(60_000, 90),
        "ETHUSDT": synthetic(3_000, -2.5),
        "FLATUSDT": synthetic(10, 0.0),
    }
    radar = [
        {"symbol": s.symbol, "action": s.action, "confidence_pct": s.confidence_pct,
         "entry": s.entry, "stop_loss": s.stop_loss, "take_profit": s.take_profit,
         "risk_level": s.risk["level"], "reasons": list(s.reasons)}
        for s in scan_radar(markets)
    ]
    print(json.dumps({"paper_only": True, "orders_submitted": False, "radar": radar,
                      "backtest_BTCUSDT": backtest("BTCUSDT", markets["BTCUSDT"])},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
