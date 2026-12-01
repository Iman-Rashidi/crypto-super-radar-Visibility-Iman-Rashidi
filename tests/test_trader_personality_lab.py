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
