"""Crypto Super Radar — paper-only radar, risk, signals, backtest and ledger.

Safety contract
---------------
* Pure standard library. No network, no API keys, no exchange client.
* Nothing in this module can place a real order. ``PaperAccount`` only
  mutates an in-memory simulated ledger.
* Signals are research output, not financial advice and not a promise
  of profit. Every signal carries its reasons and its invalidation
  (stop-loss) price so a human can audit it.
* Backtests never look ahead: a signal computed from candles up to
  index ``i`` is executed at the open of candle ``i + 1`` at the
  earliest, with fees and slippage charged on both sides. When a
  candle touches both stop-loss and take-profit, the stop is assumed
  to fill first (conservative).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

__all__ = [
    "Candle",
    "RiskConfig",
    "Signal",
    "Trade",
    "PaperAccount",
    "sma",
    "ema",
    "rsi",
    "macd",
    "atr",
    "bollinger",
    "assess_risk",
    "generate_signal",
    "scan_radar",
    "backtest",
    "position_size",
]


# ---------------------------------------------------------------- candles
@dataclass(frozen=True)
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def __post_init__(self) -> None:
        for name in ("open", "high", "low", "close", "volume"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"candle {name} must be a finite number")
        if min(self.open, self.high, self.low, self.close) <= 0:
            raise ValueError("candle prices must be positive")
        if self.volume < 0:
            raise ValueError("candle volume must not be negative")
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise ValueError("candle high/low inconsistent with open/close")

    @classmethod
    def from_mapping(cls, row: Mapping[str, object]) -> "Candle":
        return cls(
            ts=int(row.get("ts", row.get("timestamp", 0))),  # type: ignore[arg-type]
            open=float(row["open"]),  # type: ignore[arg-type]
            high=float(row["high"]),  # type: ignore[arg-type]
            low=float(row["low"]),  # type: ignore[arg-type]
            close=float(row["close"]),  # type: ignore[arg-type]
            volume=float(row.get("volume", 0.0)),  # type: ignore[arg-type]
        )


def _closes(candles: Sequence[Candle]) -> list[float]:
    return [c.close for c in candles]


# ------------------------------------------------------------- indicators
def sma(values: Sequence[float], period: int) -> float | None:
    if period <= 0 or len(values) < period:
        return None
    return sum(values[-period:]) / period


def ema(values: Sequence[float], period: int) -> float | None:
    if period <= 0 or len(values) < period:
        return None
    k = 2.0 / (period + 1)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = value * k + result * (1 - k)
    return result


def rsi(values: Sequence[float], period: int = 14) -> float | None:
    if len(values) < period + 1:
        return None
    gains = losses = 0.0
    for prev, cur in zip(values[-period - 1 : -1], values[-period:]):
        change = cur - prev
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def macd(values: Sequence[float], fast: int = 12, slow: int = 26, signal: int = 9) -> dict[str, float] | None:
    if len(values) < slow + signal:
        return None
    line: list[float] = []
    for end in range(slow, len(values) + 1):
        f, s = ema(values[:end], fast), ema(values[:end], slow)
        if f is None or s is None:
            return None
        line.append(f - s)
    sig = ema(line, signal)
    if sig is None:
        return None
    return {"macd": line[-1], "signal": sig, "histogram": line[-1] - sig}


def atr(candles: Sequence[Candle], period: int = 14) -> float | None:
    if len(candles) < 2:
        return None
    ranges = []
    for prev, cur in zip(candles, candles[1:]):
        ranges.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
    window = ranges[-period:]
    return sum(window) / len(window)


def bollinger(values: Sequence[float], period: int = 20, mult: float = 2.0) -> dict[str, float] | None:
    mid = sma(values, period)
    if mid is None:
        return None
    window = values[-period:]
    variance = sum((v - mid) ** 2 for v in window) / period
    sd = math.sqrt(variance)
    return {"upper": mid + mult * sd, "middle": mid, "lower": mid - mult * sd, "width_pct": (2 * mult * sd / mid * 100) if mid else 0.0}


def _max_drawdown_pct(values: Sequence[float]) -> float:
    peak, worst = -math.inf, 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            worst = max(worst, (peak - value) / peak * 100)
    return worst


# ------------------------------------------------------------------- risk
@dataclass(frozen=True)
class RiskConfig:
    max_risk_per_trade_pct: float = 1.0     # of equity, at the stop-loss
    max_position_pct: float = 25.0          # of equity, notional cap
    daily_loss_cap_pct: float = 3.0         # kill switch for the day
    max_drawdown_cap_pct: float = 15.0      # kill switch from peak equity
    stop_atr_mult: float = 2.0
    take_profit_atr_mult: float = 3.0
    min_reward_risk: float = 1.2
    fee_pct: float = 0.1
    slippage_pct: float = 0.05

    def __post_init__(self) -> None:
        for name in ("max_risk_per_trade_pct", "max_position_pct", "daily_loss_cap_pct",
                     "max_drawdown_cap_pct", "stop_atr_mult", "take_profit_atr_mult"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if self.max_position_pct > 100:
            raise ValueError("max_position_pct must not exceed 100 (no leverage in paper mode)")
        if self.fee_pct < 0 or self.slippage_pct < 0:
            raise ValueError("fee/slippage must not be negative")


def assess_risk(candles: Sequence[Candle]) -> dict[str, object]:
    """Transparent 0-100 risk score from observable candle evidence only."""
    if len(candles) < 20:
        return {"score": None, "level": "UNKNOWN", "reasons": ["insufficient_data"]}
    closes = _closes(candles)
    last = closes[-1]
    a = atr(candles) or 0.0
    atr_pct = a / last * 100 if last else 0.0
    drawdown = _max_drawdown_pct(closes[-60:])
    volumes = [c.volume for c in candles]
    vol_now, vol_base = sma(volumes, 5), sma(volumes, 30)
    volume_ratio = (vol_now / vol_base) if vol_now is not None and vol_base else None
    gaps = [abs(cur.open - prev.close) / prev.close * 100 for prev, cur in zip(candles[-20:], candles[-19:])]
    max_gap = max(gaps) if gaps else 0.0
    r = rsi(closes)

    score, reasons = 0.0, []
    if atr_pct > 4:
        score += 30; reasons.append(f"high_volatility_atr_{atr_pct:.2f}pct")
    elif atr_pct > 2:
        score += 18; reasons.append(f"elevated_volatility_atr_{atr_pct:.2f}pct")
    elif atr_pct > 1:
        score += 8; reasons.append(f"moderate_volatility_atr_{atr_pct:.2f}pct")
    if drawdown > 25:
        score += 25; reasons.append(f"deep_recent_drawdown_{drawdown:.1f}pct")
    elif drawdown > 12:
        score += 14; reasons.append(f"recent_drawdown_{drawdown:.1f}pct")
    if volume_ratio is not None and volume_ratio < 0.5:
        score += 18; reasons.append("thin_volume_liquidity_risk")
    elif volume_ratio is not None and volume_ratio > 3:
        score += 10; reasons.append("volume_spike_instability")
    if max_gap > 3:
        score += 15; reasons.append(f"large_price_gap_{max_gap:.2f}pct")
    if r is not None and (r > 80 or r < 20):
        score += 12; reasons.append(f"rsi_extreme_{r:.0f}")
    score = min(100.0, score)
    level = "LOW" if score < 25 else "MEDIUM" if score < 50 else "HIGH" if score < 75 else "EXTREME"
    return {
        "score": round(score, 1), "level": level, "reasons": reasons or ["no_major_risk_flags"],
        "atr_pct": round(atr_pct, 3), "recent_drawdown_pct": round(drawdown, 2),
        "volume_ratio": round(volume_ratio, 3) if volume_ratio is not None else None,
        "max_gap_pct": round(max_gap, 3), "rsi": round(r, 1) if r is not None else None,
    }


def position_size(equity: float, entry: float, stop: float, config: RiskConfig = RiskConfig()) -> float:
    """Units to buy so a stop-out loses at most the configured risk budget."""
    if equity <= 0 or entry <= 0 or stop <= 0 or entry == stop:
        return 0.0
    risk_budget = equity * config.max_risk_per_trade_pct / 100
    by_risk = risk_budget / abs(entry - stop)
    by_cap = equity * config.max_position_pct / 100 / entry
    return max(0.0, min(by_risk, by_cap))


# ----------------------------------------------------------------- signal
@dataclass(frozen=True)
class Signal:
    symbol: str
    action: str            # LONG | SHORT | HOLD  (paper research only)
    confidence_pct: float
    entry: float
    stop_loss: float | None
    take_profit: float | None
    reward_risk: float | None
    risk: dict[str, object]
    reasons: tuple[str, ...]
    paper_only: bool = True
    orders_submitted: bool = False


def generate_signal(symbol: str, candles: Sequence[Candle], config: RiskConfig = RiskConfig()) -> Signal:
    risk = assess_risk(candles)
    closes = _closes(candles)
    last = closes[-1] if closes else 0.0
    if len(candles) < 35 or last <= 0:
        return Signal(symbol, "HOLD", 0.0, last, None, None, None, risk, ("insufficient_data",))
    if risk["level"] == "EXTREME":
        return Signal(symbol, "HOLD", 0.0, last, None, None, None, risk, ("risk_extreme_no_trade",))

    fast, slow = ema(closes, 12), ema(closes, 26)
    r, m, bb, a = rsi(closes), macd(closes), bollinger(closes), atr(candles)
    score, reasons = 0.0, []
    if fast is not None and slow is not None:
        separation_pct = abs(fast - slow) / last * 100
        if separation_pct < 0.15:
            reasons.append("ema_separation_too_small_no_trend")
        elif fast > slow:
            score += 2; reasons.append("ema12_above_ema26_uptrend")
        else:
            score -= 2; reasons.append("ema12_below_ema26_downtrend")
        if separation_pct >= 0.15 and last > slow:
            score += 0.5; reasons.append("price_above_ema26")
        elif separation_pct >= 0.15 and last < slow:
            score -= 0.5; reasons.append("price_below_ema26")
    if m is not None:
        if m["macd"] > 0:
            score += 0.5; reasons.append("macd_line_positive")
        elif m["macd"] < 0:
            score -= 0.5; reasons.append("macd_line_negative")
        if abs(m["histogram"]) / last * 100 >= 0.02:
            if m["histogram"] > 0:
                score += 1.0; reasons.append("macd_histogram_positive")
            else:
                score -= 1.0; reasons.append("macd_histogram_negative")
    if r is not None:
        if 50 < r < 70:
            score += 1; reasons.append(f"rsi_healthy_momentum_{r:.0f}")
        elif 30 < r < 50:
            score -= 1; reasons.append(f"rsi_weak_momentum_{r:.0f}")
        elif r >= 70:
            # Overbought warns, but a strong trend can stay overbought;
            # it must not single-handedly cancel trend evidence.
            score -= 0.5; reasons.append(f"rsi_overbought_caution_{r:.0f}")
        elif r <= 30:
            score += 0.5; reasons.append(f"rsi_oversold_bounce_watch_{r:.0f}")
    if bb is not None:
        if last > bb["middle"]:
            score += 0.5; reasons.append("price_above_bollinger_middle")
        else:
            score -= 0.5; reasons.append("price_below_bollinger_middle")
    volumes = [c.volume for c in candles]
    vol_now, vol_base = sma(volumes, 5), sma(volumes, 30)
    if vol_now is not None and vol_base and vol_now > 1.5 * vol_base and score != 0:
        score += 0.5 if score > 0 else -0.5
        reasons.append("volume_confirms_move")

    confidence = round(min(90.0, abs(score) / 5.5 * 100), 1)
    if abs(score) < 2.0 or a is None or a <= 0:
        return Signal(symbol, "HOLD", confidence, last, None, None, None, risk,
                      tuple(reasons) + ("evidence_too_weak_or_no_atr",))
    direction = 1 if score > 0 else -1
    stop = last - direction * config.stop_atr_mult * a
    target = last + direction * config.take_profit_atr_mult * a
    if stop <= 0:
        return Signal(symbol, "HOLD", confidence, last, None, None, None, risk,
                      tuple(reasons) + ("stop_loss_not_positive",))
    rr = abs(target - last) / abs(last - stop)
    if rr < config.min_reward_risk:
        return Signal(symbol, "HOLD", confidence, last, None, None, round(rr, 2), risk,
                      tuple(reasons) + ("reward_risk_below_minimum",))
    return Signal(symbol, "LONG" if direction > 0 else "SHORT", confidence, last,
                  round(stop, 10), round(target, 10), round(rr, 2), risk, tuple(reasons))


def scan_radar(markets: Mapping[str, Sequence[Candle]], config: RiskConfig = RiskConfig()) -> list[Signal]:
    """Rank many symbols; strongest auditable evidence first, HOLDs last."""
    signals = [generate_signal(symbol, candles, config) for symbol, candles in markets.items()]
    return sorted(signals, key=lambda s: (s.action == "HOLD", -s.confidence_pct, s.symbol))


# ------------------------------------------------------------ paper ledger
@dataclass
class Trade:
    symbol: str
    side: str               # LONG | SHORT
    qty: float
    entry: float
    exit: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    fees: float = 0.0
    pnl: float | None = None
    exit_reason: str | None = None
    opened_ts: int = 0
    closed_ts: int | None = None


@dataclass
class PaperAccount:
    """In-memory simulated account with hard loss caps. Never real money."""

    starting_cash: float = 10_000.0
    config: RiskConfig = field(default_factory=RiskConfig)
    cash: float = field(init=False)
    positions: dict[str, Trade] = field(default_factory=dict)
    closed: list[Trade] = field(default_factory=list)
    peak_equity: float = field(init=False)
    day_start_equity: float = field(init=False)

    def __post_init__(self) -> None:
        if self.starting_cash <= 0:
            raise ValueError("starting_cash must be positive")
        self.cash = self.starting_cash
        self.peak_equity = self.starting_cash
        self.day_start_equity = self.starting_cash

    def equity(self, prices: Mapping[str, float] | None = None) -> float:
        total = self.cash
        for symbol, pos in self.positions.items():
            price = (prices or {}).get(symbol, pos.entry)
            direction = 1 if pos.side == "LONG" else -1
            total += pos.qty * pos.entry + direction * pos.qty * (price - pos.entry)
        return total

    def kill_switch(self, prices: Mapping[str, float] | None = None) -> str | None:
        equity = self.equity(prices)
        self.peak_equity = max(self.peak_equity, equity)
        if equity <= self.day_start_equity * (1 - self.config.daily_loss_cap_pct / 100):
            return "daily_loss_cap_reached"
        if equity <= self.peak_equity * (1 - self.config.max_drawdown_cap_pct / 100):
            return "max_drawdown_cap_reached"
        return None

    def start_new_day(self, prices: Mapping[str, float] | None = None) -> None:
        self.day_start_equity = self.equity(prices)

    def open_from_signal(self, signal: Signal, ts: int = 0) -> Trade | None:
        if signal.action not in {"LONG", "SHORT"} or signal.stop_loss is None:
            return None
        if signal.symbol in self.positions or self.kill_switch() is not None:
            return None
        entry = signal.entry * (1 + self.config.slippage_pct / 100) if signal.action == "LONG" \
            else signal.entry * (1 - self.config.slippage_pct / 100)
        qty = position_size(self.equity(), entry, signal.stop_loss, self.config)
        cost = qty * entry
        fee = cost * self.config.fee_pct / 100
        if qty <= 0 or cost + fee > self.cash:
            return None
        self.cash -= cost + fee
        trade = Trade(signal.symbol, signal.action, qty, entry, None,
                      signal.stop_loss, signal.take_profit, fee, None, None, ts)
        self.positions[signal.symbol] = trade
        return trade

    def close(self, symbol: str, price: float, reason: str = "manual", ts: int = 0) -> Trade | None:
        pos = self.positions.pop(symbol, None)
        if pos is None or price <= 0:
            return None
        exit_price = price * (1 - self.config.slippage_pct / 100) if pos.side == "LONG" \
            else price * (1 + self.config.slippage_pct / 100)
        direction = 1 if pos.side == "LONG" else -1
        gross = direction * pos.qty * (exit_price - pos.entry)
        exit_fee = pos.qty * exit_price * self.config.fee_pct / 100
        pos.exit, pos.exit_reason, pos.closed_ts = exit_price, reason, ts
        pos.fees += exit_fee
        pos.pnl = gross - pos.fees
        self.cash += pos.qty * pos.entry + gross - exit_fee
        self.closed.append(pos)
        return pos

    def mark(self, candle_by_symbol: Mapping[str, Candle]) -> list[Trade]:
        """Apply stop-loss / take-profit on one new candle per symbol.

        Stop is checked before target: if both are touched in the same
        candle the conservative outcome (stop) is booked.
        """
        closed_now = []
        for symbol, candle in candle_by_symbol.items():
            pos = self.positions.get(symbol)
            if pos is None:
                continue
            hit_stop = pos.stop_loss is not None and (
                candle.low <= pos.stop_loss if pos.side == "LONG" else candle.high >= pos.stop_loss)
            hit_target = pos.take_profit is not None and (
                candle.high >= pos.take_profit if pos.side == "LONG" else candle.low <= pos.take_profit)
            if hit_stop:
                closed_now.append(self.close(symbol, pos.stop_loss, "stop_loss", candle.ts))  # type: ignore[arg-type]
            elif hit_target:
                closed_now.append(self.close(symbol, pos.take_profit, "take_profit", candle.ts))  # type: ignore[arg-type]
        return [t for t in closed_now if t is not None]


# ---------------------------------------------------------------- backtest
def backtest(symbol: str, candles: Sequence[Candle], config: RiskConfig = RiskConfig(),
             starting_cash: float = 10_000.0, warmup: int = 40) -> dict[str, object]:
    """Walk-forward backtest with next-open execution; no look-ahead."""
    account = PaperAccount(starting_cash=starting_cash, config=config)
    equity_curve: list[float] = []
    for i in range(len(candles)):
        candle = candles[i]
        # 1) manage an open position with this candle's range
        account.mark({symbol: candle})
        # 2) signal from history up to i, executed at next candle open
        if symbol not in account.positions and warmup <= i < len(candles) - 1:
            signal = generate_signal(symbol, candles[: i + 1], config)
            if signal.action in {"LONG", "SHORT"}:
                nxt = candles[i + 1]
                executable = Signal(symbol, signal.action, signal.confidence_pct, nxt.open,
                                    signal.stop_loss, signal.take_profit, signal.reward_risk,
                                    signal.risk, signal.reasons)
                account.open_from_signal(executable, ts=nxt.ts)
        equity_curve.append(account.equity({symbol: candle.close}))
    if symbol in account.positions and candles:
        account.close(symbol, candles[-1].close, "end_of_data", candles[-1].ts)
    final = account.equity()
    wins = [t for t in account.closed if (t.pnl or 0) > 0]
    returns = [(b - a) / a for a, b in zip(equity_curve, equity_curve[1:]) if a > 0]
    sharpe = None
    if len(returns) > 2:
        mean = sum(returns) / len(returns)
        sd = math.sqrt(sum((r - mean) ** 2 for r in returns) / len(returns))
        sharpe = round(mean / sd * math.sqrt(len(returns)), 3) if sd > 0 else None
    return {
        "symbol": symbol, "paper_only": True, "orders_submitted": False,
        "starting_cash": starting_cash, "final_equity": round(final, 2),
        "total_return_pct": round((final - starting_cash) / starting_cash * 100, 3),
        "trades": len(account.closed),
        "win_rate_pct": round(len(wins) / len(account.closed) * 100, 1) if account.closed else None,
        "max_drawdown_pct": round(_max_drawdown_pct(equity_curve), 3) if equity_curve else None,
        "sharpe_like": sharpe,
        "total_fees": round(sum(t.fees for t in account.closed), 2),
        "kill_switch": account.kill_switch(),
        "closed_trades": [
            {"side": t.side, "qty": round(t.qty, 8), "entry": t.entry, "exit": t.exit,
             "pnl": round(t.pnl, 2) if t.pnl is not None else None, "exit_reason": t.exit_reason}
            for t in account.closed
        ],
        "disclaimer": "Backtest on supplied candles only; past simulation is not a promise of future profit.",
    }
