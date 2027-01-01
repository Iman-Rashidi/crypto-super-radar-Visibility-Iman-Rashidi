"""Demo-learning entry policy (2027-01-01 reprogram).

This module is deliberately deterministic and side-effect free.  It never
places an order, reads a secret, or talks to an exchange.  An executor may
only use its ``approved`` result after its own Demo/Testnet account checks.

Design goals from the BloFin Demo loss audit:
* one clear hypothesis: trend regime + pullback location + fresh trigger;
* no late trend chasing and no Elliott-wave entry requirement;
* correlated same-direction exposure is capped;
* three AI supervisors have separate, non-overlapping mandates;
* a supervisor that is unavailable / rate-limited / out of tokens is not a
  market veto.  The robot keeps scanning and may enter in Demo when at
  least one available supervisor approves, no in-scope veto exists, and all
  deterministic hard gates pass;
* protective exits are outside this module and must never be blocked by it.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

POLICY_VERSION = "DEMO_LEARNING_2027_01_01_V1"
DEMO_ENVIRONMENTS = frozenset({"demo", "testnet", "paper"})
MIN_ENTRY_SCORE = 65.0
MAX_LEVERAGE = 1.0
MAX_RISK_PCT_PER_TRADE = 0.25
MAX_SAME_DIRECTION_POSITIONS = 2
MAX_DAILY_LOSS_PCT = 1.0
MIN_NET_REWARD_RISK = 1.8
MAX_SPREAD_BPS = 8.0
MAX_DATA_AGE_SECONDS = 120.0
MAX_EMA_DISTANCE_PCT = 1.5

SUPERVISOR_TASKS: dict[str, dict[str, Any]] = {
    "technical_structure": {
        "task_fa": "فقط روند، پولبک و تریگر ورود",
        "allowed_reasons": frozenset(
            {"TREND_CONFLICT", "PULLBACK_INVALID", "TRIGGER_STALE", "CHASING_PRICE"}
        ),
    },
    "risk_execution": {
        "task_fa": "فقط ریسک، نسبت سود/زیان خالص، هم‌بستگی و سقف زیان",
        "allowed_reasons": frozenset(
            {"RISK_TOO_HIGH", "NET_RR_TOO_LOW", "CORRELATION_LIMIT", "DAILY_LOSS_LIMIT"}
        ),
    },
    "context_data_quality": {
        "task_fa": "فقط تازگی داده، اسپرد، فاندینگ و کیفیت داده",
        "allowed_reasons": frozenset(
            {"STALE_DATA", "SPREAD_TOO_WIDE", "FUNDING_CROWDED", "DATA_INCONSISTENT"}
        ),
    },
}

UNAVAILABLE_STATUSES = frozenset(
    {
        "UNAVAILABLE",
        "RATE_LIMITED",
        "TOKEN_LOW",
        "QUOTA_EXHAUSTED",
        "TIMEOUT",
        "ERROR",
        "NOT_CALLED",
        "UNKNOWN",
    }
)


@dataclass(frozen=True)
class SupervisorReview:
    supervisor: str
    status: str
    reason_code: str = ""
    provider: str = ""

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "SupervisorReview":
        return cls(
            supervisor=str(value.get("supervisor") or value.get("role") or "").strip(),
            status=str(value.get("status") or "UNKNOWN").strip().upper(),
            reason_code=str(value.get("reason_code") or "").strip().upper(),
            provider=str(value.get("provider") or "").strip(),
        )


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def score_demo_signal(signal: Mapping[str, Any]) -> dict[str, Any]:
    """Return a transparent 0..100 score; Elliott is research-only (0 pts)."""
    regime = str(signal.get("regime") or "").strip().lower()
    direction = str(signal.get("direction") or signal.get("signal") or "").strip().upper()
    adx = _finite(signal.get("adx_1h"))
    rsi = _finite(signal.get("rsi_15m"), 50.0)
    volume_ratio = _finite(signal.get("volume_ratio"))
    ema_distance_pct = abs(_finite(signal.get("ema_distance_pct"), 99.0))

    trend = 25.0 if regime == "trend" and adx >= 20 else 15.0 if regime == "trend" and adx >= 18 else 0.0
    pullback = (
        25.0
        if signal.get("pullback_confirmed") is True and ema_distance_pct <= 0.8
        else 15.0
        if signal.get("pullback_confirmed") is True and ema_distance_pct <= MAX_EMA_DISTANCE_PCT
        else 0.0
    )
    trigger = 20.0 if signal.get("trigger_confirmed") is True else 0.0
    volume = 10.0 if volume_ratio >= 1.2 else 5.0 if volume_ratio >= 1.0 else 0.0
    if direction == "LONG":
        rsi_score = 10.0 if 45 <= rsi <= 68 else 5.0 if 40 <= rsi <= 72 else 0.0
    elif direction == "SHORT":
        rsi_score = 10.0 if 32 <= rsi <= 55 else 5.0 if 28 <= rsi <= 60 else 0.0
    else:
        rsi_score = 0.0
    quality = 10.0 if signal.get("funding_ok") is True and signal.get("spread_ok") is True else 0.0
    parts = {
        "trend_regime": trend,
        "pullback_location": pullback,
        "fresh_trigger": trigger,
        "volume": volume,
        "rsi_not_extreme": rsi_score,
        "funding_spread_quality": quality,
        "elliott_research_only": 0.0,
    }
    return {"score": min(100.0, sum(parts.values())), "score_parts": parts}


def evaluate_demo_learning_entry(
    signal: Mapping[str, Any],
    reviews: Sequence[SupervisorReview | Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Evaluate a proposed Demo/Testnet entry.  Never submits an order."""
    environment = str(signal.get("environment") or "").strip().lower()
    direction = str(signal.get("direction") or signal.get("signal") or "").strip().upper()
    scored = score_demo_signal(signal)
    hard_blocks: list[str] = []

    if environment not in DEMO_ENVIRONMENTS:
        hard_blocks.append("NOT_DEMO_TESTNET_OR_PAPER")
    if direction not in {"LONG", "SHORT"}:
        hard_blocks.append("NO_DIRECTION")
    if str(signal.get("regime") or "").strip().lower() != "trend":
        hard_blocks.append("RANGE_OR_UNKNOWN_REGIME_NO_TRADE")
    if scored["score"] < MIN_ENTRY_SCORE:
        hard_blocks.append("SCORE_BELOW_65")
    if abs(_finite(signal.get("ema_distance_pct"), 99.0)) > MAX_EMA_DISTANCE_PCT:
        hard_blocks.append("CHASING_PRICE_TOO_FAR_FROM_EMA21")
    if _finite(signal.get("leverage"), 99.0) > MAX_LEVERAGE:
        hard_blocks.append("LEVERAGE_ABOVE_1X")
    if _finite(signal.get("risk_pct"), 99.0) > MAX_RISK_PCT_PER_TRADE:
        hard_blocks.append("RISK_ABOVE_0_25_PCT")
    if int(_finite(signal.get("same_direction_positions"), 99.0)) >= MAX_SAME_DIRECTION_POSITIONS:
        hard_blocks.append("SAME_DIRECTION_POSITION_LIMIT_2")
    if _finite(signal.get("daily_loss_pct")) >= MAX_DAILY_LOSS_PCT:
        hard_blocks.append("DAILY_LOSS_LIMIT_1_PCT")
    if _finite(signal.get("net_reward_risk")) < MIN_NET_REWARD_RISK:
        hard_blocks.append("NET_RR_BELOW_1_8_AFTER_COSTS")
    if _finite(signal.get("spread_bps"), 999.0) > MAX_SPREAD_BPS:
        hard_blocks.append("SPREAD_ABOVE_8_BPS")
    if _finite(signal.get("data_age_seconds"), 999999.0) > MAX_DATA_AGE_SECONDS:
        hard_blocks.append("STALE_DATA")
    if signal.get("stop_loss_present") is not True or signal.get("take_profit_present") is not True:
        hard_blocks.append("MANDATORY_TP_SL_MISSING")
    if signal.get("ambiguous_order_state") is True:
        hard_blocks.append("AMBIGUOUS_ORDER_STATE_RECONCILE_FIRST")

    normalized = [
        review if isinstance(review, SupervisorReview) else SupervisorReview.from_mapping(review)
        for review in reviews
    ]
    approvals: list[str] = []
    vetoes: list[dict[str, str]] = []
    unavailable: list[dict[str, str]] = []
    ignored_out_of_scope: list[dict[str, str]] = []

    for review in normalized:
        task = SUPERVISOR_TASKS.get(review.supervisor)
        if task is None:
            ignored_out_of_scope.append(
                {"supervisor": review.supervisor, "reason_code": "UNKNOWN_SUPERVISOR_ROLE"}
            )
            continue
        if review.status in UNAVAILABLE_STATUSES:
            unavailable.append(
                {"supervisor": review.supervisor, "status": review.status, "provider": review.provider}
            )
        elif review.status in {"APPROVE", "APPROVED"}:
            approvals.append(review.supervisor)
        elif review.status in {"VETO", "REJECT", "REJECTED"}:
            if review.reason_code in task["allowed_reasons"]:
                vetoes.append(
                    {"supervisor": review.supervisor, "reason_code": review.reason_code}
                )
            else:
                ignored_out_of_scope.append(
                    {"supervisor": review.supervisor, "reason_code": review.reason_code or "MISSING_REASON"}
                )
        else:
            unavailable.append(
                {"supervisor": review.supervisor, "status": review.status, "provider": review.provider}
            )

    # One available approval is enough in Demo learning.  Unavailability
    # (including token/quota exhaustion) is telemetry, never a market veto.
    supervisor_ok = bool(approvals) and not vetoes
    approved = not hard_blocks and supervisor_ok
    if approved:
        status = "APPROVED_DEMO_LEARNING"
    elif hard_blocks:
        status = "NO_TRADE_HARD_GATE"
    elif vetoes:
        status = "NO_TRADE_SUPERVISOR_VETO_SHADOW_ONLY"
    else:
        status = "NO_TRADE_WAITING_FOR_ONE_SUPERVISOR_SCAN_CONTINUES"

    return {
        "policy_version": POLICY_VERSION,
        "approved": approved,
        "status": status,
        "environment": environment,
        "direction": direction,
        "score": scored["score"],
        "score_parts": scored["score_parts"],
        "hard_blocks": hard_blocks,
        "supervisor_tasks": {
            name: task["task_fa"] for name, task in SUPERVISOR_TASKS.items()
        },
        "supervisor_approvals": approvals,
        "supervisor_vetoes": vetoes,
        "supervisors_unavailable": unavailable,
        "ignored_out_of_scope_reviews": ignored_out_of_scope,
        "fallback_rule": "TOKEN_LOW/RATE_LIMITED/ERROR != VETO; >=1 approval + no in-scope veto + hard gates",
        "shadow_trade_required": bool(vetoes),
        "orders_submitted": False,
        "protective_exits_blocked": False,
    }
