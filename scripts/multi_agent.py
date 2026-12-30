"""TradingAgents-style multi-agent decision engine (rule-based, no LLM key).

Architecture inspired by TauricResearch/TradingAgents (Apache-2.0):
four analysts (technical, news/trend proxy, sentiment/momentum,
fundamental/liquidity) -> Bullish vs Bearish debate -> Trader ->
Risk Management team with veto -> final decision manager.

No external code is executed and no API key is needed. Inputs are
public OHLCV candles only. News/fundamental analysts are transparent
proxies from market data (trend regime, liquidity/volatility), not
real news or company fundamentals; that limitation is reported.
Demo/paper only: this module never places orders.
"""
from __future__ import annotations

import json
import math
import urllib.request

BINANCE_PUBLIC = "https://data-api.binance.vision/api/v3/klines"


def ema(values, period):
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    x = sum(values[:period]) / period
    for v in values[period:]:
        x = v * k + x * (1 - k)
    return x


def rsi(values, period=14):
    if len(values) <= period:
        return 50.0
    gains = losses = 0.0
    for i in range(len(values) - period, len(values)):
        d = values[i] - values[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100 - 100 / (1 + rs)


def clamp(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))


def pct_change(values, bars):
    if len(values) <= bars or values[-1 - bars] == 0:
        return 0.0
    return (values[-1] / values[-1 - bars] - 1) * 100


def analyse(candles):
    """candles: list of dicts with open/high/low/close/volume (oldest first)."""
    closes = [c["close"] for c in candles]
    volumes = [c["volume"] for c in candles]
    price = closes[-1]
    e20, e50 = ema(closes, 20), ema(closes, 50)
    r14 = rsi(closes)
    ret24, ret168 = pct_change(closes, 24), pct_change(closes, 168)
    atr_pct = 0.0
    if len(candles) > 14:
        ranges = [(c["high"] - c["low"]) / c["close"] * 100 for c in candles[-14:]]
        atr_pct = sum(ranges) / len(ranges)
    vol_recent = sum(volumes[-24:]) / max(1, min(24, len(volumes)))
    vol_base = sum(volumes[-168:]) / max(1, min(168, len(volumes)))
    vol_ratio = vol_recent / vol_base if vol_base else 1.0
    liquidity_usdt = vol_recent * price

    # 1) Technical analyst
    tech = 0.0
    reasons_t = []
    if e20 and e50:
        sep = (e20 - e50) / price * 100
        tech += clamp(sep / 0.5) * 0.6
        reasons_t.append(f"EMA20/50 separation {sep:+.2f}%")
        tech += 0.2 if price > e20 else -0.2
        reasons_t.append("price above EMA20" if price > e20 else "price below EMA20")
    tech += clamp((r14 - 50) / 25) * 0.2
    reasons_t.append(f"RSI {r14:.1f}")

    # 2) News/trend analyst (proxy: market regime from 24h/7d trend)
    news = clamp(ret24 / 3) * 0.5 + clamp(ret168 / 8) * 0.5
    reasons_n = [f"24h trend {ret24:+.2f}%", f"7d trend {ret168:+.2f}% (proxy, no live news feed)"]

    # 3) Sentiment/momentum analyst
    streak = 0
    for i in range(len(closes) - 1, 0, -1):
        if closes[i] > closes[i - 1]:
            streak = streak + 1 if streak >= 0 else 1
        elif closes[i] < closes[i - 1]:
            streak = streak - 1 if streak <= 0 else -1
        else:
            break
        if abs(streak) >= 6:
            break
    sent = clamp(streak / 4) * 0.5 + clamp((vol_ratio - 1)) * 0.3 + clamp((r14 - 50) / 30) * 0.2
    if r14 >= 75:
        sent -= 0.4  # overheated sentiment is a contrarian warning
    if r14 <= 25:
        sent += 0.4
    reasons_s = [f"candle streak {streak:+d}", f"volume ratio {vol_ratio:.2f}x", f"RSI {r14:.1f}"]

    # 4) Fundamental/liquidity analyst (proxy: liquidity + volatility quality)
    fund = 0.0
    reasons_f = [f"avg hourly liquidity ~{liquidity_usdt:,.0f} USDT", f"ATR {atr_pct:.2f}%/h"]
    if liquidity_usdt >= 1_000_000:
        fund += 0.4
    elif liquidity_usdt >= 100_000:
        fund += 0.15
    else:
        fund -= 0.5
        reasons_f.append("thin liquidity")
    if atr_pct <= 0.35:
        fund += 0.3
    elif atr_pct >= 0.9:
        fund -= 0.5
        reasons_f.append("extreme volatility")
    # Direction comes from trend quality, magnitude from liquidity health.
    fund = clamp(fund) * (1 if news >= 0 else -1) if abs(news) > 0.05 else clamp(fund) * 0.3

    agents = {
        "technical": {"score": round(clamp(tech), 3), "reasons": reasons_t},
        "news_trend": {"score": round(clamp(news), 3), "reasons": reasons_n},
        "sentiment": {"score": round(clamp(sent), 3), "reasons": reasons_s},
        "fundamental_liquidity": {"score": round(clamp(fund), 3), "reasons": reasons_f},
    }
    weights = {"technical": 0.35, "news_trend": 0.25, "sentiment": 0.2,
               "fundamental_liquidity": 0.2}
    consensus = sum(agents[k]["score"] * weights[k] for k in agents)

    bull = [f"{k}: {v['score']:+.2f}" for k, v in agents.items() if v["score"] > 0.1]
    bear = [f"{k}: {v['score']:+.2f}" for k, v in agents.items() if v["score"] < -0.1]
    debate = {"bullish": bull, "bearish": bear,
              "bull_score": round(sum(v["score"] for v in agents.values() if v["score"] > 0), 3),
              "bear_score": round(sum(v["score"] for v in agents.values() if v["score"] < 0), 3)}

    # Risk management team: veto power.
    vetoes = []
    if atr_pct >= 0.9:
        vetoes.append(f"volatility too high (ATR {atr_pct:.2f}%/h)")
    if r14 >= 78:
        vetoes.append(f"RSI overheated ({r14:.1f})")
    if r14 <= 22:
        vetoes.append(f"RSI capitulation zone ({r14:.1f})")
    if liquidity_usdt < 100_000:
        vetoes.append("liquidity too thin")
    signs = [1 if v["score"] > 0.1 else -1 if v["score"] < -0.1 else 0 for v in agents.values()]
    agree_long = sum(1 for s in signs if s > 0)
    agree_short = sum(1 for s in signs if s < 0)
    if max(agree_long, agree_short) < 3:
        vetoes.append(f"no 3-of-4 analyst agreement (long {agree_long}, short {agree_short})")

    # Trader + final decision manager.
    decision = "NO_TRADE"
    if not vetoes:
        if consensus >= 0.30 and agree_long >= 3:
            decision = "LONG"
        elif consensus <= -0.30 and agree_short >= 3:
            decision = "SHORT"
    return {
        "price": price, "ema20": e20, "ema50": e50, "rsi": round(r14, 2),
        "ret24_pct": round(ret24, 3), "ret168_pct": round(ret168, 3),
        "atr_pct": round(atr_pct, 3), "volume_ratio": round(vol_ratio, 3),
        "agents": agents, "debate": debate,
        "consensus": round(consensus, 3),
        "risk_vetoes": vetoes, "risk_approved": not vetoes,
        "decision": decision,
        "note": "rule-based multi-agent, no LLM key; news/fundamental are market-data proxies",
    }


def fetch_candles(symbol="BTC", interval="1h", limit=200):
    url = f"{BINANCE_PUBLIC}?symbol={symbol}USDT&interval={interval}&limit={limit}"
    req = urllib.request.Request(url, headers={"User-Agent": "crypto-super-radar-demo"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        rows = json.loads(resp.read().decode())
    return [{"open": float(r[1]), "high": float(r[2]), "low": float(r[3]),
             "close": float(r[4]), "volume": float(r[5])} for r in rows]


def decide(symbol="BTC"):
    result = analyse(fetch_candles(symbol))
    result["symbol"] = symbol
    return result


if __name__ == "__main__":
    import sys
    print(json.dumps(decide(sys.argv[1] if len(sys.argv) > 1 else "BTC"),
                     ensure_ascii=False, indent=2))
