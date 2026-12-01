"""Behavioral observation for the ALPHA trader personality.

This module is telemetry-only: it never submits, amends, or cancels exchange orders.
It records the opportunity the profile would consider and compares it with the
base engine/execution outcome. Missing sentiment or whale data stays unavailable.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

PROFILE_ID = "ALPHA"
PROFILE_ENTRY_SCORE_FLOOR = 38.0


def _finite_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def evaluate_alpha_observation(
    result: Mapping[str, Any], *, cycle_id: str = "", observed_at_utc: str = "",
    symbol: str = "",
) -> dict[str, Any]:
    """Create an auditable ALPHA opportunity score from existing market evidence."""
    signal = str(result.get("signal") or "NO_TRADE").strip().upper()
    if signal not in {"LONG", "SHORT"}:
        signal = "NO_TRADE"

    status = str(result.get("status") or "UNKNOWN").strip().upper()
    score = _finite_number(result.get("confidence_score"))
    if score is None:
        score = _finite_number(result.get("confirmation_score"))

    proof = _mapping(result.get("market_data_proof"))
    quote = _mapping(result.get("market_quote"))
    contract = _mapping(result.get("contract_specs"))
    score_parts = _mapping(result.get("score_parts"))
    sentiment = _mapping(result.get("fear_greed") or result.get("sentiment"))
    whale = _mapping(result.get("whale_flow") or result.get("whale_activity"))
    execution = _mapping(result.get("execution_result"))

    quote_age_ms = _finite_number(quote.get("quote_age_ms"))
    common_asof = proof.get("common_asof") is True
    contracts_verified = proof.get("contract_specs_verified") is True
    valid_quote = quote_age_ms is not None and quote_age_ms <= 60_000
    has_valid_market_evidence = common_asof and contracts_verified and valid_quote

    exchange_order_id = str(execution.get("exchange_order_id") or "")
    base_order_submitted = bool(result.get("orders_submitted")) or bool(exchange_order_id)
    executed = (
        str(execution.get("status") or "").upper() == "FILLED"
        and bool(exchange_order_id)
        and _finite_number(execution.get("filled_size")) not in (None, 0.0)
    )

    if executed:
        profile_decision = "FILLED_TRADE_OBSERVED"
    elif base_order_submitted:
        profile_decision = "ORDER_SUBMITTED_FILL_UNCONFIRMED"
    elif signal in {"LONG", "SHORT"} and has_valid_market_evidence and score is not None and score >= PROFILE_ENTRY_SCORE_FLOOR:
        profile_decision = "ALPHA_ENTRY_CANDIDATE"
    elif signal in {"LONG", "SHORT"} and not has_valid_market_evidence:
        profile_decision = "DATA_OR_MARKET_PROOF_INSUFFICIENT"
    elif signal in {"LONG", "SHORT"} and score is None:
        profile_decision = "SCORE_UNAVAILABLE"
    else:
        profile_decision = "NO_DIRECTIONAL_OPPORTUNITY"

    # A candidate is a missed opportunity only when no order submission or
    # exchange order identity exists. Pending/unconfirmed orders are separate.
    base_filled = executed
    missed_candidate = (
        profile_decision == "ALPHA_ENTRY_CANDIDATE"
        and not base_order_submitted
    )
    profile_reason = {
        "FILLED_TRADE_OBSERVED": "EXCHANGE_FILL_CONFIRMED",
        "ORDER_SUBMITTED_FILL_UNCONFIRMED": "ORDER_EXISTS_BUT_FILL_NOT_CONFIRMED",
        "ALPHA_ENTRY_CANDIDATE": "ALPHA_SCORE_AND_MARKET_PROOF_PASSED_NO_ORDER",
        "DATA_OR_MARKET_PROOF_INSUFFICIENT": "MARKET_PROOF_MISSING_OR_STALE",
        "SCORE_UNAVAILABLE": "ENTRY_SCORE_MISSING",
        "NO_DIRECTIONAL_OPPORTUNITY": "NO_DIRECTIONAL_SIGNAL",
    }[profile_decision]
    return {
        "profile_id": PROFILE_ID,
        "profile_version": 1,
        "cycle_id": str(cycle_id or ""),
        "observed_at_utc": str(observed_at_utc or ""),
        "symbol": str(result.get("symbol") or result.get("instrument_id") or symbol or ""),
        "signal": signal,
        "signal_id": str(result.get("signal_id") or ""),
        "regime": str(result.get("regime") or ""),
        "base_status": status,
        "base_reason": str(result.get("reason") or result.get("reason_fa") or "")[:500],
        "base_entry_skipped_reason": str(result.get("entry_skipped_reason") or "")[:240],
        "base_signal_score": score,
        "alpha_score_floor": PROFILE_ENTRY_SCORE_FLOOR,
        "profile_decision": profile_decision,
        "profile_reason": profile_reason,
        "missed_opportunity_candidate": bool(missed_candidate),
        "base_orders_submitted": bool(base_order_submitted),
        "base_engine_filled": bool(base_filled),
        "market_proof": {
            "common_asof": common_asof,
            "contract_specs_verified": contracts_verified,
            "contract_specs_evidence": dict(contract),
            "quote_age_ms": quote_age_ms,
            "valid": bool(has_valid_market_evidence),
        },
        "indicator_evidence": dict(score_parts),
        "sentiment_evidence": dict(sentiment) if sentiment else {"status": "UNAVAILABLE"},
        "whale_evidence": dict(whale) if whale else {"status": "UNAVAILABLE"},
        "execution_evidence": {
            "status": str(execution.get("status") or "NOT_FILLED"),
            "exchange_order_id": exchange_order_id,
            "filled_size": str(execution.get("filled_size") or ""),
            "position_id": str(execution.get("position_id") or ""),
            "orders_submitted_flag": bool(result.get("orders_submitted")),
        },
        "profile_mode": (
            "ACTIVE_DEMO_POLICY" if result.get("trader_personality_active") is True
            else "SHADOW_OBSERVER"
        ),
        "execution_authority": "NONE_TELEMETRY_ONLY",
    }


# Backward-compatible alias for legacy read-only consumers.
evaluate_risk_taker_observation = evaluate_alpha_observation
