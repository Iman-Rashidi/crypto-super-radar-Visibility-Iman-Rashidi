"""Walk-forward backtest: old EMA/RSI rule vs multi-agent decision.

Public Binance Vision 1h candles, no lookahead (decision at bar i uses
candles up to i, entry at close i, TP +2% / SL -1% checked on later
bars), fees+slippage 0.24 USDT per 100 USDT trade, 12h cooldown,
max 3 open positions. Paper only; past results prove nothing.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from multi_agent import analyse, ema, fetch_candles, rsi  # noqa: E402

SYMBOLS = ["BTC", "ETH", "SOL", "XRP", "LINK"]


def old_signal(candles):
    closes = [c["close"] for c in candles]
    price, e20, e50, r14 = closes[-1], ema(closes, 20), ema(closes, 50), rsi(closes)
    if not e20 or not e50:
        return "NO_TRADE"
    sep = abs(e20 - e50) / price * 100
    if sep >= 0.1 and price > e20 > e50 and 50 <= r14 <= 60:
        return "LONG"
    if sep >= 0.1 and price < e20 < e50 and 35 <= r14 <= 50:
        return "SHORT"
    return "NO_TRADE"


def run(data, signal_fn):
    open_pos, cooldown, closed = {}, {}, []
    n = min(len(v) for v in data.values())
    for i in range(200, n):
        for sym, candles in data.items():
            price = candles[i]["close"]
            if sym in open_pos:
                pos = open_pos[sym]
                change = (price / pos["entry"] - 1) * 100 * (1 if pos["side"] == "LONG" else -1)
                if change >= 2 or change <= -1 or i == n - 1:
                    pnl = change - 0.24  # 100 USDT notional, fees+slippage
                    closed.append({"symbol": sym, "side": pos["side"],
                                   "pnl": round(pnl, 3), "bars": i - pos["i"]})
                    cooldown[sym] = i + 12
                    del open_pos[sym]
            elif len(open_pos) < 3 and i >= cooldown.get(sym, 0):
                sig = signal_fn(candles[: i + 1])
                if sig in ("LONG", "SHORT"):
                    open_pos[sym] = {"side": sig, "entry": price, "i": i}
    wins = sum(1 for t in closed if t["pnl"] > 0)
    return {"trades": len(closed), "wins": wins,
            "win_rate_pct": round(wins / len(closed) * 100, 1) if closed else None,
            "pnl_usdt_per_100": round(sum(t["pnl"] for t in closed), 2),
            "closed": closed[-10:]}


def main():
    data = {s: fetch_candles(s, limit=1000) for s in SYMBOLS}
    result = {
        "data": "Binance Vision public 1h candles, 1000 bars/symbol, walk-forward",
        "old_ema_rsi": run(data, old_signal),
        "multi_agent": run(data, lambda c: analyse(c)["decision"]),
        "live_decisions": {s: analyse(data[s])["decision"] for s in SYMBOLS},
        "note": "paper backtest only; profitability not proven",
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


if __name__ == "__main__":
    main()
