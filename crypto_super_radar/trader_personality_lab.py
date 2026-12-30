"""Behavioral observation for the ALPHA trader personality.

This module scores opportunities from existing evidence; it never submits, amends,
or cancels exchange orders. Missing sentiment or whale data stays unavailable.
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
        "fear_greed": dict(result.get("fear_greed")) if isinstance(result.get("fear_greed"), Mapping) else {"status": "UNAVAILABLE", "index": None, "label": "UNAVAILABLE"},
        "market_psychology_evidence": dict(result.get("market_psychology_evidence")) if isinstance(result.get("market_psychology_evidence"), Mapping) else {},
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


def calculate_market_fear_greed(
    *, price_change_1h_pct: Any = None, price_change_24h_pct: Any = None,
    volume_ratio: Any = None, funding_rate: Any = None,
    divergence_type: Any = None,
) -> dict[str, Any]:
    """Calculate an auditable per-market 0-100 index from four real evidence groups.

    The composite is UNAVAILABLE unless price momentum, volume, funding and
    confirmed divergence are all available. No proxy or synthetic sentiment is used.
    """
    def clamp(value: float) -> float:
        return round(max(0.0, min(100.0, value)), 2)

    p1, p24 = _finite_number(price_change_1h_pct), _finite_number(price_change_24h_pct)
    vr, funding = _finite_number(volume_ratio), _finite_number(funding_rate)
    divergence = str(divergence_type or "").strip().upper()
    components: dict[str, Any] = {}

    if p1 is not None and p24 is not None:
        components["price_momentum"] = {
            "status": "AVAILABLE",
            "score": clamp(50.0 + (p1 * 5.0 + p24 * 1.5) / 2.0),
            "price_change_1h_pct": p1, "price_change_24h_pct": p24,
            "source": "BLOFIN_COMPLETED_15M_CANDLES",
        }
    else:
        components["price_momentum"] = {"status": "UNAVAILABLE", "score": None}

    if vr is not None and vr >= 0:
        components["volume"] = {
            "status": "AVAILABLE", "score": clamp(50.0 + (vr - 1.0) * 20.0),
            "volume_ratio_vs_previous_20": vr,
            "source": "BLOFIN_COMPLETED_15M_CANDLES",
        }
    else:
        components["volume"] = {"status": "UNAVAILABLE", "score": None}

    if funding is not None:
        components["funding"] = {
            "status": "AVAILABLE", "score": clamp(50.0 + funding * 10000.0),
            "funding_rate": funding, "source": "BLOFIN_REGULAR_FUNDING_HISTORY",
        }
    else:
        components["funding"] = {"status": "UNAVAILABLE", "score": None}

    if divergence in {"BULLISH", "BEARISH", "NONE"}:
        divergence_score = {"BULLISH": 80.0, "BEARISH": 20.0, "NONE": 50.0}[divergence]
        components["divergence"] = {
            "status": "AVAILABLE", "score": divergence_score,
            "type": divergence, "source": "CONFIRMED_RSI_PIVOTS",
        }
    else:
        components["divergence"] = {"status": "UNAVAILABLE", "score": None}

    available = [item["score"] for item in components.values() if item.get("status") == "AVAILABLE"]
    complete = len(available) == 4
    index = round(sum(available) / 4.0, 2) if complete else None
    label = ("FEAR" if index < 40 else "GREED" if index > 60 else "NEUTRAL") if complete else "UNAVAILABLE"
    return {
        "status": "AVAILABLE" if complete else "UNAVAILABLE",
        "index": index, "label": label, "scale": "0-100",
        "components": components,
        "method": "equal_weight_mean_of_price_momentum_volume_funding_confirmed_divergence",
        "missing_components": [key for key, item in components.items() if item.get("status") != "AVAILABLE"],
    }


def rank_alpha_opportunity(
    result: Mapping[str, Any], *, learning_context: str = "",
) -> dict[str, Any]:
    """Rank one ALPHA candidate from auditable directional evidence and verified history.

    Missing components are excluded and weights are renormalized. This score only
    ranks opportunities; it cannot relax market-proof, Groq, or execution risk gates.
    """
    parts = _mapping(result.get("score_parts"))
    psychology = _mapping(result.get("market_psychology_evidence"))
    fear_greed = _mapping(result.get("fear_greed"))
    signal = str(result.get("signal") or "NO_TRADE").upper()
    base = _finite_number(result.get("confidence_score"))
    if base is None:
        base = _finite_number(result.get("confirmation_score"))
    components: dict[str, Any] = {}

    if base is not None:
        components["base_signal"] = {"score": max(0.0, min(100.0, base)), "weight": 0.55}
    momentum = _finite_number(parts.get("momentum_alignment_score", parts.get("momentum_score")))
    if momentum is not None:
        components["momentum"] = {"score": max(0.0, min(100.0, momentum)), "weight": 0.20}
    divergence = _finite_number(parts.get("volume_divergence_score", parts.get("divergence_score")))
    if divergence is not None:
        components["volume_divergence"] = {"score": max(0.0, min(100.0, divergence)), "weight": 0.15}
    fg = _finite_number(fear_greed.get("index"))
    if fg is None:
        fg = _finite_number(psychology.get("directional_alignment_score"))
    if fg is not None:
        # Convert market-wide fear/greed into a side-aware contrarian risk signal.
        aligned = fg if signal == "LONG" else 100.0 - fg if signal == "SHORT" else 50.0
        components["market_psychology"] = {"score": max(0.0, min(100.0, aligned)), "weight": 0.10}

    weight_sum = sum(item["weight"] for item in components.values())
    raw_score = (
        sum(item["score"] * item["weight"] for item in components.values()) / weight_sum
        if weight_sum else None
    )
    historical_win_rate = None
    historical_samples = 0
    import re
    sample_match = re.search(r"VERIFIED_FINAL_SAMPLES=(\d+)", str(learning_context))
    win_match = re.search(r"WIN_RATE_PCT=([0-9]+(?:\.[0-9]+)?)", str(learning_context))
    if sample_match and win_match:
        historical_samples = int(sample_match.group(1))
        historical_win_rate = float(win_match.group(1))
    history_adjustment = 0.0
    if historical_samples >= 5 and historical_win_rate is not None:
        if historical_win_rate >= 65.0:
            history_adjustment = 3.0
        elif historical_win_rate < 35.0:
            history_adjustment = -3.0
    final_score = round(max(0.0, min(100.0, raw_score + history_adjustment)), 2) if raw_score is not None else None
    return {
        "status": "AVAILABLE" if final_score is not None else "UNAVAILABLE",
        "rank_score": final_score,
        "components": components,
        "learning_adjustment": history_adjustment,
        "verified_history_samples": historical_samples,
        "verified_history_win_rate_pct": historical_win_rate,
        "method": "weighted_available_evidence_with_verified_history_adjustment",
        "execution_authority": "RANKING_ONLY_GROQ_AND_RISK_GATES_UNCHANGED",
    }


# Backward-compatible alias for legacy read-only consumers.
evaluate_risk_taker_observation = evaluate_alpha_observation
