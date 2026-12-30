"""Turso-backed ALPHA decision/outcome journal and read-only dashboard snapshot."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
import json
import sqlite3

from .learning_experience_memory import LearningExperienceMemory, build_historical_context_for_prompt


def _prepare_connection(connection: Any) -> None:
    if isinstance(connection, sqlite3.Connection) and connection.row_factory is None:
        connection.row_factory = sqlite3.Row


def alpha_experience_id(cycle_id: str, symbol: str) -> str:
    return f"alpha:{str(cycle_id)}:{str(symbol).upper()}"


def record_alpha_decision(connection: Any, *, cycle_id: str, symbol: str,
                          result: Mapping[str, Any]) -> dict[str, Any]:
    _prepare_connection(connection)
    experience_id = str(result.get("learning_experience_id") or alpha_experience_id(cycle_id, symbol))
    observation = result.get("alpha_observation") if isinstance(result.get("alpha_observation"), Mapping) else {}
    consensus = result.get("ai_consensus") if isinstance(result.get("ai_consensus"), Mapping) else {}
    review = result.get("ai_review") if isinstance(result.get("ai_review"), Mapping) else {}
    decision = {
        "personality": "ALPHA",
        "prediction": {
            "signal": str(result.get("signal") or "NO_TRADE").upper(),
            "profile_decision": observation.get("profile_decision", "UNAVAILABLE"),
            "confidence_score": result.get("confidence_score"),
            "signal_id": result.get("signal_id"),
        },
        "groq_vote": {
            "reviewer_id": "groq",
            "status": review.get("status") or consensus.get("status") or "NOT_RECORDED",
            "decision": review.get("decision") or consensus.get("decision") or "UNKNOWN",
            "model": review.get("returned_model") or review.get("model"),
            "request_attempted": review.get("request_attempted"),
            "response_source": review.get("response_source"),
            "response_validated": review.get("response_validated"),
            "model_verified": review.get("model_verified"),
            "reason": str(review.get("reason") or "")[:400],
        },
    }
    proof = result.get("market_data_proof") if isinstance(result.get("market_data_proof"), Mapping) else {}
    funding_proof = proof.get("funding") if isinstance(proof.get("funding"), Mapping) else {}
    input_snapshot = {
        "fear_greed": result.get("fear_greed") or {"status": "UNAVAILABLE"},
        "market_psychology_evidence": result.get("market_psychology_evidence") or {},
        "market_data_proof": {
            "source": proof.get("source"), "asof_utc": proof.get("asof_utc"),
            "common_asof": proof.get("common_asof"),
            "contract_specs_verified": proof.get("contract_specs_verified"),
        },
        "funding_rate": result.get("funding_rate", funding_proof.get("funding_rate")),
        "score_parts": result.get("score_parts") if isinstance(result.get("score_parts"), Mapping) else {},
    }
    saved = LearningExperienceMemory(connection).record_decision(
        experience_id=experience_id,
        event_id=f"alpha-decision:{cycle_id}:{str(symbol).upper()}",
        engine_id="CRYPTO_SUPER_RADAR_ALPHA",
        challenge_id="CHALLENGE_1_V2",
        cycle_id=f"{cycle_id}:{str(symbol).upper()}",
        decision_mode="BOT_ONLY",
        environment="BLOFIN_DEMO",
        decision=decision, input_snapshot=input_snapshot,
        market="BLOFIN_DEMO", symbol=str(symbol), timeframe="15M",
        model_version="ALPHA_V1_GROQ_SOLE_REVIEWER",
        dataset_version="BLOFIN_DEMO_COMPLETED_CANDLES_AND_FUNDING",
    )
    return {"experience_id": experience_id, "inserted": bool(saved.get("inserted")), "status": "DECISION_RECORDED"}


def record_alpha_outcome(connection: Any, *, state: Mapping[str, Any],
                          outcome: Mapping[str, Any], exit_reason: str) -> dict[str, Any]:
    _prepare_connection(connection)
    experience_id = str(state.get("learning_experience_id") or "")
    if not experience_id:
        return {"status": "NO_LINKED_EXPERIENCE"}
    try:
        pnl = float(outcome.get("net_pnl"))
    except (TypeError, ValueError, OverflowError):
        return {"status": "FINAL_NET_PNL_UNAVAILABLE"}
    if not (pnl == pnl and abs(pnl) != float("inf")):
        return {"status": "FINAL_NET_PNL_UNAVAILABLE"}
    realized = "PROFIT" if pnl > 1e-8 else "LOSS" if pnl < -1e-8 else "BREAKEVEN"
    correctness = "CORRECT" if realized == "PROFIT" else "INCORRECT" if realized == "LOSS" else "UNKNOWN"
    saved = LearningExperienceMemory(connection).record_outcome(
        experience_id=experience_id, event_id=f"{experience_id}:final-outcome",
        decision_correctness=correctness, realized_result=realized,
        realized_net_pnl=pnl, pnl_currency="USDT", final=True,
        evidence={
            "source": "BLOFIN_DEMO_CLOSED_POSITION_HISTORY",
            "position_id": str(state.get("position_id") or ""),
            "instrument_id": str(state.get("instrument_id") or ""),
            "side": str(state.get("side") or ""),
            "exit_reason": str(exit_reason or "UNKNOWN")[:80],
            "history_ids": list(outcome.get("history_ids") or [])[:30],
        },
    )
    return {"status": "OUTCOME_RECORDED", "inserted": bool(saved.get("inserted")), "realized_result": realized, "realized_net_pnl": pnl}


def alpha_learning_context(connection: Any, symbol: str) -> str:
    _prepare_connection(connection)
    try:
        rows = LearningExperienceMemory(connection).recent_experiences(limit=40, challenge_id="CHALLENGE_1_V2")
        return build_historical_context_for_prompt(rows, str(symbol), lookback=20) or "NO_VERIFIED_HISTORY"
    except Exception:
        return "LEARNING_HISTORY_UNAVAILABLE"


def alpha_dashboard_snapshot(connection: Any, *, personality_active: bool | None = None) -> dict[str, Any]:
    _prepare_connection(connection)
    memory = LearningExperienceMemory(connection)
    observations = connection.execute(
        "SELECT observed_at_utc,profile_decision,payload_json FROM trader_personality_observations "
        "WHERE profile_id='ALPHA' ORDER BY observed_at_utc DESC LIMIT 5"
    ).fetchall()
    latest_observation = {}
    if observations:
        try:
            latest_observation = json.loads(observations[0]["payload_json"] or "{}")
        except (TypeError, ValueError):
            latest_observation = {}
    cycle_rows = connection.execute(
        "SELECT cycle_id,finished_at_utc,payload_json FROM challenge1_v2_autopilot_cycles "
        "ORDER BY finished_at_utc DESC LIMIT 5"
    ).fetchall()
    latest_cycle = {}
    recent_votes = []
    for row in cycle_rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not latest_cycle:
            latest_cycle = {"cycle_id": row["cycle_id"], "finished_at_utc": row["finished_at_utc"], **payload}
        reviews = payload.get("ai_reviews") if isinstance(payload.get("ai_reviews"), list) else []
        if not reviews and isinstance(payload.get("ai_review"), Mapping):
            reviews = [{"reviewer_id": "groq", "review": payload.get("ai_review")}]
        for item in reviews:
            if not isinstance(item, Mapping):
                continue
            review = item.get("review") if isinstance(item.get("review"), Mapping) else item
            if str(item.get("reviewer_id") or review.get("reviewer_id") or "").lower() == "groq" or "groq" in str(review.get("provider") or "").lower():
                recent_votes.append({
                    "cycle_id": row["cycle_id"], "reviewer": "Groq",
                    "model": review.get("returned_model") or review.get("model") or "UNAVAILABLE",
                    "decision": review.get("decision") or review.get("status") or "UNAVAILABLE",
                    "verified": review.get("model_verified") is True and review.get("response_validated") is True,
                    "request_attempted": review.get("request_attempted"),
                    "reason": str(review.get("reason") or review.get("reason_fa") or "")[:240],
                })
    experiences = memory.recent_experiences(limit=100, challenge_id="CHALLENGE_1_V2")
    outcome_count = sum(1 for exp in experiences for event in exp.get("events", []) if event.get("event_type") == "OUTCOME_LABELLED")
    decision_count = sum(1 for exp in experiences for event in exp.get("events", []) if event.get("event_type") == "DECISION_RECORDED")
    pending_count = max(0, decision_count - outcome_count)
    integrity = memory.integrity_report(limit=100)
    active = personality_active if personality_active is not None else latest_cycle.get("trader_personality_active") is True
    return {
        "status": "OK", "personality": "ALPHA", "active": bool(active), "environment": "BLOFIN_DEMO",
        "fear_greed": latest_observation.get("fear_greed") or {"status": "UNAVAILABLE", "index": None, "label": "UNAVAILABLE"},
        "latest_observation": {
            "symbol": latest_observation.get("symbol"),
            "profile_decision": latest_observation.get("profile_decision"),
            "observed_at_utc": latest_observation.get("observed_at_utc"),
        },
        "groq_recent_votes": recent_votes[:5],
        "learning_memory": {
            "status": "AVAILABLE" if integrity.get("status") == "PASS" else "INTEGRITY_CHECK_FAILED",
            "decision_count": decision_count, "outcome_count": outcome_count,
            "pending_outcome_count": pending_count, "verified_experiences": len(experiences),
            "integrity": integrity,
        },
        "latest_cycle": {"cycle_id": latest_cycle.get("cycle_id"), "finished_at_utc": latest_cycle.get("finished_at_utc")},
        "read_only": True, "orders_submitted": False,
    }
