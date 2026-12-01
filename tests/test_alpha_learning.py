from __future__ import annotations

import inspect
import json
import sqlite3
from unittest.mock import patch

from crypto_super_radar import web_app
from crypto_super_radar.trader_personality_lab import calculate_market_fear_greed
from crypto_super_radar.alpha_learning import (
    alpha_dashboard_snapshot, alpha_learning_context,
    record_alpha_decision, record_alpha_outcome,
)


def test_fear_greed_uses_all_four_real_evidence_groups():
    result = calculate_market_fear_greed(
        price_change_1h_pct=1.2, price_change_24h_pct=4.0,
        volume_ratio=1.8, funding_rate=0.0002, divergence_type="BULLISH",
    )
    assert result["status"] == "AVAILABLE"
    assert 0 <= result["index"] <= 100
    assert result["label"] in {"FEAR", "NEUTRAL", "GREED"}
    assert all(item["status"] == "AVAILABLE" for item in result["components"].values())
    assert result["method"].startswith("equal_weight_mean")


def test_missing_market_evidence_is_explicitly_unavailable_not_synthesized():
    result = calculate_market_fear_greed(
        price_change_1h_pct=1.2, price_change_24h_pct=None,
        volume_ratio=1.8, funding_rate=0.0002, divergence_type="UNKNOWN",
    )
    assert result["status"] == "UNAVAILABLE"
    assert result["index"] is None
    assert "price_momentum" in result["missing_components"]
    assert "divergence" in result["missing_components"]
    assert result["components"]["funding"]["status"] == "AVAILABLE"


def _seed_cycle_tables(db, result, cycle_id="cycle-1", symbol="BTC-USDT"):
    db.execute("""CREATE TABLE trader_personality_observations (
        cycle_id TEXT, symbol TEXT, profile_id TEXT, observed_at_utc TEXT,
        profile_decision TEXT, missed_opportunity_candidate INTEGER, payload_json TEXT,
        PRIMARY KEY(cycle_id,symbol,profile_id))""")
    db.execute("""CREATE TABLE challenge1_v2_autopilot_cycles (
        cycle_id TEXT, symbol TEXT, started_at_utc TEXT, finished_at_utc TEXT,
        environment TEXT, mode TEXT, status TEXT, signal TEXT, reason TEXT,
        orders_submitted INTEGER, payload_json TEXT, PRIMARY KEY(cycle_id,symbol))""")
    observation = {
        "profile_id": "ALPHA", "symbol": symbol, "profile_decision": "ALPHA_ENTRY_CANDIDATE",
        "observed_at_utc": "2026-12-01T22:00:00Z",
        "fear_greed": result["fear_greed"],
    }
    db.execute("INSERT INTO trader_personality_observations VALUES (?,?,?,?,?,?,?)", (
        cycle_id, symbol, "ALPHA", observation["observed_at_utc"],
        observation["profile_decision"], 0, json.dumps(observation),
    ))
    cycle = {
        "trader_personality_active": True,
        "ai_reviews": [{"reviewer_id": "groq", "review": result["ai_review"]}],
    }
    db.execute("INSERT INTO challenge1_v2_autopilot_cycles VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
        cycle_id, symbol, "2026-12-01T21:59:00Z", "2026-12-01T22:00:00Z",
        "BLOFIN_DEMO", "DEMO_AUTOPILOT", "ANALYSIS_READY", "LONG", "",
        0, json.dumps(cycle),
    ))


def _decision_result():
    return {
        "signal": "LONG", "confidence_score": 61, "signal_id": "sig-1",
        "alpha_observation": {"profile_decision": "ALPHA_ENTRY_CANDIDATE"},
        "ai_review": {
            "status": "APPROVED", "decision": "APPROVE", "reviewer_id": "groq",
            "returned_model": "openai/gpt-oss-20b", "request_attempted": True,
            "response_source": "LIVE_API", "response_validated": True, "model_verified": True,
        },
        "fear_greed": {"status": "AVAILABLE", "index": 72, "label": "GREED"},
        "market_psychology_evidence": {"price_change_1h_pct": 1.2},
        "market_data_proof": {"source": "BLOFIN_DEMO_REST", "common_asof": True},
        "score_parts": {"momentum": 12},
    }


def test_learning_cycle_links_prediction_groq_vote_and_final_exchange_outcome():
    db = sqlite3.connect(":memory:")
    result = _decision_result()
    saved = record_alpha_decision(db, cycle_id="cycle-1", symbol="BTC-USDT", result=result)
    assert saved["status"] == "DECISION_RECORDED"
    state = {
        "learning_experience_id": saved["experience_id"], "position_id": "position-1",
        "instrument_id": "BTC-USDT", "side": "LONG",
    }
    outcome = record_alpha_outcome(
        db, state=state,
        outcome={"net_pnl": "12.5", "history_ids": ["hist-1"]},
        exit_reason="POSITION_MANAGER_CLOSE",
    )
    assert outcome["status"] == "OUTCOME_RECORDED"
    assert outcome["realized_result"] == "PROFIT"
    context = alpha_learning_context(db, "BTC-USDT")
    assert isinstance(context, str)
    from crypto_super_radar.learning_experience_memory import LearningExperienceMemory
    experience = LearningExperienceMemory(db).get_experience(saved["experience_id"])
    assert [event["event_type"] for event in experience["events"]] == ["DECISION_RECORDED", "OUTCOME_LABELLED"]
    assert experience["events"][0]["payload"]["decision"]["groq_vote"]["reviewer_id"] == "groq"


def test_learning_memory_accepts_multiple_symbols_in_one_autopilot_cycle():
    db = sqlite3.connect(":memory:")
    first = record_alpha_decision(db, cycle_id="shared-cycle", symbol="BTC-USDT", result=_decision_result())
    second = record_alpha_decision(db, cycle_id="shared-cycle", symbol="ETH-USDT", result=_decision_result())
    assert first["experience_id"] != second["experience_id"]
    from crypto_super_radar.learning_experience_memory import LearningExperienceMemory
    memory = LearningExperienceMemory(db)
    assert memory.get_experience(first["experience_id"])["cycle_id"] == "shared-cycle:BTC-USDT"
    assert memory.get_experience(second["experience_id"])["cycle_id"] == "shared-cycle:ETH-USDT"


def test_dashboard_snapshot_exposes_alpha_groq_fear_greed_and_memory_summary():
    db = sqlite3.connect(":memory:")
    result = _decision_result()
    record_alpha_decision(db, cycle_id="cycle-1", symbol="BTC-USDT", result=result)
    _seed_cycle_tables(db, result)
    snapshot = alpha_dashboard_snapshot(db)
    assert snapshot["status"] == "OK"
    assert snapshot["personality"] == "ALPHA"
    assert snapshot["active"] is True
    assert snapshot["fear_greed"]["index"] == 72
    assert snapshot["groq_recent_votes"][0]["reviewer"] == "Groq"
    assert snapshot["learning_memory"]["decision_count"] == 1
    assert snapshot["learning_memory"]["pending_outcome_count"] == 1
    assert snapshot["read_only"] is True and snapshot["orders_submitted"] is False


def test_render_dashboard_alpha_card_and_read_only_status_route():
    db = sqlite3.connect(":memory:")
    result = _decision_result()
    record_alpha_decision(db, cycle_id="cycle-1", symbol="BTC-USDT", result=result)
    _seed_cycle_tables(db, result)
    with patch("crypto_super_radar.database.storage_backend", return_value="TURSO_CLOUD_SQLITE"), \
         patch("crypto_super_radar.database.connect_database", return_value=db):
        payload = web_app._alpha_dashboard_snapshot()
    assert payload["status"] == "OK"
    assert payload["fear_greed"]["index"] == 72
    source = inspect.getsource(web_app.Handler.do_GET)
    assert 'parsed.path == "/api/alpha/status"' in source
    assert 'id="alpha-personality-panel"' in source
    assert payload["orders_submitted"] is False
