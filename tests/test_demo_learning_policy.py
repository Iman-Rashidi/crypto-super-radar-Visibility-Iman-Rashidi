from crypto_super_radar.demo_learning_policy import evaluate_demo_learning_entry


def good_signal(**overrides):
    signal = {
        "environment": "demo",
        "direction": "LONG",
        "regime": "trend",
        "adx_1h": 24,
        "pullback_confirmed": True,
        "ema_distance_pct": 0.5,
        "trigger_confirmed": True,
        "volume_ratio": 1.3,
        "rsi_15m": 55,
        "funding_ok": True,
        "spread_ok": True,
        "leverage": 1,
        "risk_pct": 0.25,
        "same_direction_positions": 1,
        "daily_loss_pct": 0.2,
        "net_reward_risk": 2.0,
        "spread_bps": 3,
        "data_age_seconds": 20,
        "stop_loss_present": True,
        "take_profit_present": True,
        "ambiguous_order_state": False,
    }
    signal.update(overrides)
    return signal


def test_one_supervisor_is_enough_when_others_run_out_of_tokens():
    result = evaluate_demo_learning_entry(
        good_signal(),
        [
            {"supervisor": "technical_structure", "status": "APPROVED", "provider": "Groq"},
            {"supervisor": "risk_execution", "status": "TOKEN_LOW", "provider": "Gemini"},
            {"supervisor": "context_data_quality", "status": "RATE_LIMITED", "provider": "OpenRouter"},
        ],
    )
    assert result["approved"] is True
    assert result["score"] == 100
    assert len(result["supervisors_unavailable"]) == 2
    assert result["orders_submitted"] is False


def test_no_supervisor_waits_but_scanning_continues():
    result = evaluate_demo_learning_entry(
        good_signal(),
        [{"supervisor": "technical_structure", "status": "TOKEN_LOW"}],
    )
    assert result["approved"] is False
    assert result["status"] == "NO_TRADE_WAITING_FOR_ONE_SUPERVISOR_SCAN_CONTINUES"


def test_in_scope_veto_blocks_and_requires_shadow_trade():
    result = evaluate_demo_learning_entry(
        good_signal(),
        [
            {"supervisor": "technical_structure", "status": "APPROVED"},
            {
                "supervisor": "risk_execution",
                "status": "VETO",
                "reason_code": "CORRELATION_LIMIT",
            },
        ],
    )
    assert result["approved"] is False
    assert result["shadow_trade_required"] is True


def test_out_of_scope_veto_does_not_create_conflict():
    result = evaluate_demo_learning_entry(
        good_signal(),
        [
            {"supervisor": "technical_structure", "status": "APPROVED"},
            {
                "supervisor": "technical_structure",
                "status": "VETO",
                "reason_code": "DAILY_LOSS_LIMIT",
            },
        ],
    )
    assert result["approved"] is True
    assert result["ignored_out_of_scope_reviews"]


def test_live_environment_and_correlation_are_hard_blocked():
    live = evaluate_demo_learning_entry(
        good_signal(environment="live"),
        [{"supervisor": "technical_structure", "status": "APPROVED"}],
    )
    correlated = evaluate_demo_learning_entry(
        good_signal(same_direction_positions=2),
        [{"supervisor": "technical_structure", "status": "APPROVED"}],
    )
    assert live["approved"] is False
    assert "NOT_DEMO_TESTNET_OR_PAPER" in live["hard_blocks"]
    assert correlated["approved"] is False
    assert "SAME_DIRECTION_POSITION_LIMIT_2" in correlated["hard_blocks"]


def test_range_chasing_and_weak_score_do_not_trade():
    result = evaluate_demo_learning_entry(
        good_signal(regime="range", ema_distance_pct=3.0, pullback_confirmed=False),
        [{"supervisor": "technical_structure", "status": "APPROVED"}],
    )
    assert result["approved"] is False
    assert "RANGE_OR_UNKNOWN_REGIME_NO_TRADE" in result["hard_blocks"]
    assert "CHASING_PRICE_TOO_FAR_FROM_EMA21" in result["hard_blocks"]
