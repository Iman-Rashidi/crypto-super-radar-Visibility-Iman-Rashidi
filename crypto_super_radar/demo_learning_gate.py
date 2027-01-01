"""Adapter from Challenge-1 V2 analysis to the demo-learning policy.

Pure and side-effect free: no order, secret, network, or exchange access.
Missing evidence stays missing and therefore blocks a new Demo entry.
Daily pacing is a goal with a hard cap, never a reason to force a trade.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .demo_learning_policy import evaluate_demo_learning_entry

DAILY_TARGET_TRADES = 3
DAILY_MAX_TRADES = 6
MIN_MINUTES_BETWEEN_ENTRIES = 45


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _age_seconds(record: Mapping[str, Any], now_ms: int | None) -> float:
    quote = _map(record.get("market_quote"))
    asof = _num(quote.get("asof_ts_ms") or quote.get("timestamp_ms") or quote.get("ts"))
    if asof is None or now_ms is None:
        return 999999.0
    return max(0.0, (now_ms - asof) / 1000.0)


def build_policy_signal(
    record: Mapping[str, Any],
    *,
    leverage: float = 1.0,
    risk_pct: float = 0.25,
    same_direction_positions: int = 99,
    daily_loss_pct: float = 99.0,
    now_ms: int | None = None,
) -> dict[str, Any]:
    direction = str(record.get("signal") or "").strip().upper()
    regime = _map(record.get("regime"))
    features = _map(record.get("features"))
    evidence = _map(record.get("challenge1_v2_evidence"))
    parts = _map(record.get("score_parts"))
    entry = _num(record.get("entry") or record.get("entry_price"))
    stop = _num(record.get("stop_loss"))
    target = _num(record.get("take_profit"))
    ema = _num(regime.get("ema21_1h") or _map(evidence.get("m15")).get("ema21"))
    ema_distance = abs(entry / ema - 1.0) * 100.0 if entry and ema else 99.0
    regime_status = str(regime.get("status") or "").strip().upper()
    regime_direction = str(regime.get("direction") or "").strip().upper()
    trend = regime_status in {"TREND", "FAST_TREND"} and regime_direction == direction
    wave4 = _map(record.get("wave4_fibonacci"))
    pullback = bool(
        record.get("wave5_entry_active") is True
        or str(wave4.get("status") or "").upper() == "WAVE_4_CONFIRMED"
        or ema_distance <= 0.8
    )
    trigger = bool(
        record.get("fast_trigger_active") is True
        or record.get("early_w3_active") is True
        or (_num(parts.get("breakout_extension")) or 0) > 0
        or (_num(parts.get("closed_candle_w5_trigger")) or 0) > 0
        or (_num(parts.get("early_w3_breakout")) or 0) > 0
    )
    funding = _num(record.get("funding_rate"))
    funding_ok = funding is not None and not (
        (direction == "LONG" and funding > 0.0005)
        or (direction == "SHORT" and funding < -0.0005)
    )
    spread_fraction = _num(record.get("spread_fraction"))
    spread_bps = spread_fraction * 10000.0 if spread_fraction is not None else 999.0
    gross_rr = _num(record.get("gross_rr"))
    if gross_rr is None and entry and stop and target and entry != stop:
        gross_rr = abs(target - entry) / abs(entry - stop)
    # Conservative cost haircut when the analyzer did not provide net RR.
    net_rr = _num(record.get("net_reward_risk"))
    if net_rr is None and gross_rr is not None:
        net_rr = gross_rr * 0.92
    volume = _num(record.get("volume_ratio") or features.get("volume_ratio"))
    if volume is None:
        volume = _num(_map(record.get("market_psychology_evidence")).get("volume_ratio_vs_previous_20"))
    return {
        "environment": "demo",
        "direction": direction,
        "regime": "trend" if trend else "range",
        "adx_1h": _num(regime.get("adx_1h") or features.get("adx_1h")) or 0.0,
        "pullback_confirmed": pullback,
        "ema_distance_pct": ema_distance,
        "trigger_confirmed": trigger,
        "volume_ratio": volume or 0.0,
        "rsi_15m": _num(record.get("rsi_15m") or features.get("rsi_15m")) or 50.0,
        "funding_ok": funding_ok,
        "spread_ok": spread_bps <= 8.0,
        "leverage": leverage,
        "risk_pct": risk_pct,
        "same_direction_positions": same_direction_positions,
        "daily_loss_pct": daily_loss_pct,
        "net_reward_risk": net_rr or 0.0,
        "spread_bps": spread_bps,
        "data_age_seconds": _age_seconds(record, now_ms),
        "stop_loss_present": bool(stop),
        "take_profit_present": bool(target),
        "ambiguous_order_state": record.get("ambiguous_order_state") is True,
    }


def supervisor_reviews_from_record(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Map existing Groq consensus to the technical supervisor only.

    The other two mandates are deterministic policy gates; unavailable AI
    providers are telemetry, not vetoes.  A Groq veto stays a technical veto.
    """
    consensus = _map(record.get("ai_consensus"))
    review = _map(record.get("ai_review"))
    status = str(review.get("status") or consensus.get("reviewer_status") or "").strip().upper()
    if consensus.get("status") == "APPROVED_BY_GROQ" and consensus.get("single_reviewer_approval") is True:
        return [{"supervisor": "technical_structure", "status": "APPROVED", "provider": "groq"},
                {"supervisor": "risk_execution", "status": "TOKEN_LOW"},
                {"supervisor": "context_data_quality", "status": "TOKEN_LOW"}]
    if status in {"VETO", "REJECT", "REJECTED"}:
        return [{"supervisor": "technical_structure", "status": "VETO", "reason_code": "TRIGGER_STALE", "provider": "groq"}]
    return [{"supervisor": "technical_structure", "status": status or "NOT_CALLED", "provider": "groq"}]


def daily_pacing(*, trades_today: int, minutes_since_last_entry: float | None,
                 score: float) -> dict[str, Any]:
    """Several Demo trades/day is the goal; quality gates are never lowered."""
    if trades_today >= DAILY_MAX_TRADES:
        return {"allowed": False, "reason": "DAILY_MAX_6_REACHED", "target": DAILY_TARGET_TRADES}
    if minutes_since_last_entry is not None and minutes_since_last_entry < MIN_MINUTES_BETWEEN_ENTRIES:
        return {"allowed": False, "reason": "MIN_45_MIN_BETWEEN_ENTRIES", "target": DAILY_TARGET_TRADES}
    if trades_today >= DAILY_TARGET_TRADES and score < 80:
        return {"allowed": False, "reason": "DAILY_TARGET_REACHED_ONLY_SCORE_80_PLUS", "target": DAILY_TARGET_TRADES}
    return {"allowed": True, "reason": "WITHIN_DAILY_PACING", "target": DAILY_TARGET_TRADES,
            "remaining_to_target": max(0, DAILY_TARGET_TRADES - trades_today)}


def evaluate_executor_gate(record: Mapping[str, Any], *, trades_today: int = 99,
                           minutes_since_last_entry: float | None = None,
                           reviews: Sequence[Mapping[str, Any]] | None = None,
                           **signal_kwargs: Any) -> dict[str, Any]:
    signal = build_policy_signal(record, **signal_kwargs)
    result = evaluate_demo_learning_entry(
        signal, list(reviews) if reviews is not None else supervisor_reviews_from_record(record))
    pacing = daily_pacing(trades_today=trades_today,
                          minutes_since_last_entry=minutes_since_last_entry,
                          score=float(result.get("score") or 0))
    result["daily_pacing"] = pacing
    result["policy_signal"] = signal
    if result["approved"] and not pacing["allowed"]:
        result["approved"] = False
        result["status"] = "NO_TRADE_DAILY_PACING"
    return result
