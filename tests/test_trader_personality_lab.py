from crypto_super_radar.trader_personality_lab import (
    PROFILE_ID,
    evaluate_risk_taker_observation,
)


def valid_candidate(**overrides):
    result = {
        "symbol": "XRP-USDT",
        "signal": "LONG",
        "status": "ANALYSIS_READY",
        "confidence_score": 48,
        "score_parts": {"rsi_zone": 10, "h1_ema21_direction": 20},
        "market_data_proof": {
            "common_asof": True,
            "contract_specs_verified": True,
        },
        "market_quote": {"quote_age_ms": 1200},
    }
    result.update(overrides)
    return result


def test_risk_taker_labels_valid_lower_score_as_candidate_without_order_authority():
    observed = evaluate_risk_taker_observation(valid_candidate(), cycle_id="cycle-1")
    assert observed["profile_id"] == PROFILE_ID
    assert observed["profile_decision"] == "RISK_TAKER_ENTRY_CANDIDATE"
    assert observed["missed_opportunity_candidate"] is True
    assert observed["execution_authority"] == "NONE_TELEMETRY_ONLY"


def test_stale_quote_is_not_promoted_to_entry_candidate():
    result = valid_candidate(market_quote={"quote_age_ms": 90_000})
    observed = evaluate_risk_taker_observation(result)
    assert observed["profile_decision"] == "DATA_OR_MARKET_PROOF_INSUFFICIENT"
    assert observed["market_proof"]["valid"] is False


def test_missing_sentiment_and_whale_data_are_explicitly_unavailable():
    observed = evaluate_risk_taker_observation(valid_candidate())
    assert observed["sentiment_evidence"] == {"status": "UNAVAILABLE"}
    assert observed["whale_evidence"] == {"status": "UNAVAILABLE"}


def test_filled_trade_requires_exchange_order_and_nonzero_fill():
    result = valid_candidate(
        execution_result={
            "status": "FILLED",
            "exchange_order_id": "demo-order-1",
            "filled_size": "2.5",
            "position_id": "position-1",
        }
    )
    observed = evaluate_risk_taker_observation(result, cycle_id="cycle-2")
    assert observed["profile_decision"] == "FILLED_TRADE_OBSERVED"
    assert observed["base_engine_filled"] is True
    assert observed["missed_opportunity_candidate"] is False


def test_no_trade_is_recorded_as_no_directional_opportunity():
    observed = evaluate_risk_taker_observation(valid_candidate(signal="NO_TRADE"))
    assert observed["profile_decision"] == "NO_DIRECTIONAL_OPPORTUNITY"


def test_persist_result_writes_profile_observation_and_base_cycle_without_order_side_effects():
    import json
    import sqlite3
    from crypto_super_radar.challenge1_v2_autopilot import persist_result

    connection = sqlite3.connect(":memory:")
    result = valid_candidate()
    result["orders_submitted"] = False
    persist_result(
        connection,
        cycle_id="cycle-persist",
        symbol="XRP-USDT",
        result=result,
        started_at="2026-12-01T06:00:00+00:00",
        finished_at="2026-12-01T06:01:00+00:00",
    )
    row = connection.execute(
        "SELECT profile_id, profile_decision, missed_opportunity_candidate, payload_json "
        "FROM trader_personality_observations"
    ).fetchone()
    assert row[0] == PROFILE_ID
    assert row[1] == "RISK_TAKER_ENTRY_CANDIDATE"
    assert row[2] == 1
    payload = json.loads(row[3])
    assert payload["execution_authority"] == "NONE_TELEMETRY_ONLY"
    assert payload["symbol"] == "XRP-USDT"
    base = connection.execute(
        "SELECT orders_submitted FROM challenge1_v2_autopilot_cycles"
    ).fetchone()
    assert base[0] == 0
    connection.close()


def test_risk_taker_demo_uses_40_point_floor_only_with_demo_guards():
    import os
    from unittest.mock import patch
    from crypto_super_radar.challenge1_v2 import entry_score_meets_threshold

    env = {
        "CHALLENGE_1_V2_TRADER_PERSONALITY": "RISK_TAKER_V1",
        "CHALLENGE_1_V2_EASY_DEMO_ENTRY_MODE": "true",
        "BLOFIN_DEMO_TRADING_ENABLED": "true",
        "BLOFIN_LIVE_ENABLED": "false",
    }
    with patch.dict(os.environ, env, clear=True):
        assert entry_score_meets_threshold(40.0)
        assert not entry_score_meets_threshold(39.99)


def test_baseline_and_live_context_keep_55_point_entry_floor():
    import os
    from unittest.mock import patch
    from crypto_super_radar.challenge1_v2 import entry_score_meets_threshold

    baseline = {
        "CHALLENGE_1_V2_TRADER_PERSONALITY": "BASELINE",
        "CHALLENGE_1_V2_EASY_DEMO_ENTRY_MODE": "true",
        "BLOFIN_DEMO_TRADING_ENABLED": "true",
        "BLOFIN_LIVE_ENABLED": "false",
    }
    with patch.dict(os.environ, baseline, clear=True):
        assert not entry_score_meets_threshold(40.0)
        assert entry_score_meets_threshold(55.0)

    live = {
        "CHALLENGE_1_V2_TRADER_PERSONALITY": "RISK_TAKER_V1",
        "CHALLENGE_1_V2_EASY_DEMO_ENTRY_MODE": "true",
        "BLOFIN_DEMO_TRADING_ENABLED": "true",
        "BLOFIN_LIVE_ENABLED": "true",
    }
    with patch.dict(os.environ, live, clear=True):
        assert not entry_score_meets_threshold(40.0)
        assert entry_score_meets_threshold(55.0)


def test_submitted_unfilled_order_is_not_mislabeled_as_missed_opportunity():
    observed = evaluate_risk_taker_observation(
        valid_candidate(
            orders_submitted=True,
            execution_result={
                "status": "NEW",
                "exchange_order_id": "demo-order-pending",
                "filled_size": "0",
                "position_id": "",
            },
        )
    )
    assert observed["profile_decision"] == "ORDER_SUBMITTED_FILL_UNCONFIRMED"
    assert observed["base_orders_submitted"] is True
    assert observed["missed_opportunity_candidate"] is False
    assert observed["execution_evidence"]["exchange_order_id"] == "demo-order-pending"


def test_easy_demo_entry_relaxations_are_disabled_when_live_flag_is_true():
    import os
    from unittest.mock import patch
    from crypto_super_radar.challenge1_v2 import _easy_demo_entry_enabled as signal_easy_demo_enabled
    from crypto_super_radar.blofin_demo_executor import _easy_demo_entry_enabled as executor_easy_demo_enabled

    env = {
        "CHALLENGE_1_V2_TRADER_PERSONALITY": "RISK_TAKER_V1",
        "CHALLENGE_1_V2_EASY_DEMO_ENTRY_MODE": "true",
        "BLOFIN_DEMO_TRADING_ENABLED": "true",
        "BLOFIN_LIVE_ENABLED": "true",
    }
    with patch.dict(os.environ, env, clear=True):
        assert signal_easy_demo_enabled() is False
        assert executor_easy_demo_enabled() is False
