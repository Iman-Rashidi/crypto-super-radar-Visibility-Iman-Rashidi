"""Formal logic + computational mathematics for the demo robot.

Every formula here is unit-tested against hand-computed values.
Demo/paper/testnet only. Kelly is capped by existing risk rules and can
never raise risk above 0.25%/trade, 1% daily loss, 1x leverage.
"""
from __future__ import annotations

import math
from typing import Mapping, Sequence

MAX_RISK_PCT = 0.25
MAX_DAILY_LOSS_PCT = 1.0


def _finite(name: str, value: float) -> float:
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite")
    return v


# ---- Formal decision logic (propositional predicates) ----
def hard_reject(*, honeypot: bool, sell_tax_pct: float, liquidity_ok: bool,
                mint_freeze_active: bool, holder_concentration_ok: bool,
                unlock_ok: bool, wash_volume: bool) -> bool:
    """HardReject := honeypot OR tax>5 OR not liquidity OR mint/freeze
    OR not concentration-ok OR not unlock-ok OR wash. Model cannot override."""
    return bool(honeypot or _finite("sell_tax_pct", sell_tax_pct) > 5.0
                or not liquidity_ok or mint_freeze_active
                or not holder_concentration_ok or not unlock_ok or wash_volume)


def colleague_veto_blocks(*, veto: bool, in_scope: bool) -> bool:
    """Blocks := veto AND in_scope. Out-of-scope veto is telemetry only."""
    return bool(veto and in_scope)


def safe_hold(*, data_error: bool, ambiguous_state: bool,
              stale_lock_unresolved: bool) -> bool:
    return bool(data_error or ambiguous_state or stale_lock_unresolved)


def entry_allowed(*, score: float, min_score: float = 65.0, regime_ok: bool,
                  risk_pct: float, daily_loss_pct: float, leverage: float,
                  same_direction: int, net_rr: float, tp_sl_present: bool,
                  data_fresh: bool, colleagues_available: int,
                  blocking_veto: bool, hold: bool) -> bool:
    """Entry := score>=min AND regime AND risk<=0.25 AND daily<=1 AND lev<=1
    AND same_direction<2 AND net_rr>=1.8 AND tp/sl AND fresh
    AND colleagues>=1 AND NOT blocking_veto AND NOT safe_hold."""
    return bool(
        _finite("score", score) >= min_score and regime_ok
        and _finite("risk_pct", risk_pct) <= MAX_RISK_PCT
        and _finite("daily_loss_pct", daily_loss_pct) <= MAX_DAILY_LOSS_PCT
        and _finite("leverage", leverage) <= 1.0
        and same_direction < 2 and _finite("net_rr", net_rr) >= 1.8
        and tp_sl_present and data_fresh and colleagues_available >= 1
        and not blocking_veto and not hold)


def protective_exit_allowed() -> bool:
    """Invariant: TP/SL/protective exits are NEVER blocked. Always True."""
    return True


# ---- Probability & statistics ----
def expectancy(pnls: Sequence[float]) -> float:
    return sum(_finite("pnl", p) for p in pnls) / len(pnls) if pnls else 0.0


def profit_factor(pnls: Sequence[float]) -> float:
    win = sum(p for p in pnls if p > 0)
    loss = -sum(p for p in pnls if p < 0)
    if loss == 0:
        return float("inf") if win > 0 else 0.0
    return win / loss


def win_rate(pnls: Sequence[float]) -> float:
    return sum(1 for p in pnls if p > 0) / len(pnls) if pnls else 0.0


def wilson_interval(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score CI for a proportion; guards small-sample win rates."""
    if n <= 0:
        return (0.0, 1.0)
    p = wins / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def brier_score(probs: Sequence[float], labels: Sequence[int]) -> float:
    if not probs or len(probs) != len(labels):
        raise ValueError("probs/labels length mismatch")
    return sum((float(p) - int(y)) ** 2 for p, y in zip(probs, labels)) / len(probs)


def net_rr(*, entry: float, stop: float, target: float, fees_pct: float = 0.0,
           spread_pct: float = 0.0, slippage_pct: float = 0.0,
           funding_pct: float = 0.0) -> float:
    """Net reward/risk after round-trip costs, in price-distance terms."""
    risk = abs(_finite("entry", entry) - _finite("stop", stop))
    reward = abs(_finite("target", target) - entry)
    cost = entry * (fees_pct + spread_pct + slippage_pct + funding_pct) / 100.0
    if risk + cost <= 0:
        raise ValueError("risk distance must be positive")
    return max(0.0, reward - cost) / (risk + cost)


def bonferroni_alpha(alpha: float = 0.05, tests: int = 1) -> float:
    """Multiple-testing guard: per-test alpha shrinks with #hypotheses."""
    if tests < 1:
        raise ValueError("tests must be >= 1")
    return alpha / tests


# ---- Optimization & risk math ----
def kelly_fraction(win_prob: float, payoff_ratio: float) -> float:
    """f* = p - (1-p)/b. Negative means no bet."""
    p, b = _finite("win_prob", win_prob), _finite("payoff_ratio", payoff_ratio)
    if not 0 <= p <= 1 or b <= 0:
        raise ValueError("win_prob in [0,1], payoff_ratio > 0")
    return p - (1 - p) / b


def capped_risk_pct(win_prob: float, payoff_ratio: float,
                    kelly_multiplier: float = 0.25) -> float:
    """Quarter-Kelly, hard-capped at 0.25% risk/trade. Never raises risk."""
    f = max(0.0, kelly_fraction(win_prob, payoff_ratio)) * kelly_multiplier
    return min(MAX_RISK_PCT, f * 100.0)


def position_size_usd(*, equity_usd: float, risk_pct: float,
                      entry: float, stop: float) -> float:
    distance_pct = abs(entry - stop) / entry * 100.0 if entry else 0.0
    if distance_pct <= 0:
        raise ValueError("stop distance must be positive")
    risk_usd = equity_usd * min(_finite("risk_pct", risk_pct), MAX_RISK_PCT) / 100.0
    return risk_usd / (distance_pct / 100.0)


def max_drawdown_pct(equity_curve: Sequence[float]) -> float:
    peak, worst = -float("inf"), 0.0
    for value in equity_curve:
        peak = max(peak, float(value))
        if peak > 0:
            worst = max(worst, (peak - float(value)) / peak * 100.0)
    return worst


def correlation(xs: Sequence[float], ys: Sequence[float]) -> float:
    if len(xs) != len(ys) or len(xs) < 2:
        raise ValueError("correlation needs equal length >= 2")
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    return num / den if den else 0.0


def basket_expected_value(*, n_tokens: int, stake_each: float,
                          outcomes: Sequence[tuple[float, float]]) -> float:
    """EV = n * stake * sum(p_i * multiple_i - p_i) over outcome scenarios.
    outcomes: (probability, exit multiple). Probabilities must sum to 1."""
    total_p = sum(p for p, _ in outcomes)
    if abs(total_p - 1.0) > 1e-9:
        raise ValueError("outcome probabilities must sum to 1")
    return n_tokens * stake_each * sum(p * (m - 1.0) for p, m in outcomes)


def staged_profit_lock_ev(*, p_2x: float, p_5x_given_2x: float,
                          p_10x_given_5x: float) -> float:
    """Expected exit multiple: sell 50% at 2x, 25% at 5x, 25% at 10x,
    remainder assumed 0 if milestone missed (conservative)."""
    for name, p in (("p_2x", p_2x), ("p_5x", p_5x_given_2x), ("p_10x", p_10x_given_5x)):
        if not 0 <= _finite(name, p) <= 1:
            raise ValueError(f"{name} in [0,1]")
    return (0.5 * 2 * p_2x + 0.25 * 5 * p_2x * p_5x_given_2x
            + 0.25 * 10 * p_2x * p_5x_given_2x * p_10x_given_5x)


# ---- Signal math (point-in-time: value at t uses data <= t only) ----
def ema(values: Sequence[float], period: int) -> list[float]:
    if period < 1 or not values:
        raise ValueError("ema needs period>=1 and values")
    k = 2.0 / (period + 1)
    out = [float(values[0])]
    for v in values[1:]:
        out.append(float(v) * k + out[-1] * (1 - k))
    return out


def rsi(values: Sequence[float], period: int = 14) -> float:
    if len(values) <= period:
        raise ValueError("rsi needs more values than period")
    gains = losses = 0.0
    for prev, cur in zip(values[-period - 1:-1], values[-period:]):
        diff = float(cur) - float(prev)
        gains += max(diff, 0.0)
        losses += max(-diff, 0.0)
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def volume_ratio(volumes: Sequence[float], period: int = 20) -> float:
    if len(volumes) < 2:
        raise ValueError("volume_ratio needs >= 2 values")
    window = volumes[-period - 1:-1] or volumes[:-1]
    avg = sum(window) / len(window)
    return float(volumes[-1]) / avg if avg else 0.0


def normalize(value: float, mean: float, std: float) -> float:
    """z = (x - mu) / sigma, sigma floored to avoid division blow-up."""
    return (_finite("value", value) - mean) / max(abs(std), 1e-9)


# ---- Neural-network math ----
def sigmoid(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, _finite("z", z)))))


def bce_loss(prob: float, label: int) -> float:
    p = min(max(float(prob), 1e-9), 1 - 1e-9)
    return -(label * math.log(p) + (1 - label) * math.log(1 - p))
