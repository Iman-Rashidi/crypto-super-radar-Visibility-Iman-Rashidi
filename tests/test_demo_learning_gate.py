from crypto_super_radar.demo_learning_gate import daily_pacing, evaluate_executor_gate

NOW = 1_800_000_000_000

def record(**overrides):
    value = {
        "signal": "LONG", "entry": 100.0, "stop_loss": 99.0, "take_profit": 102.4,
        "gross_rr": 2.4, "regime": {"status": "TREND", "direction": "LONG", "adx_1h": 24, "ema21_1h": 99.6},
        "rsi_15m": 55, "volume_ratio": 1.3, "funding_rate": 0.0001,
        "spread_fraction": 0.0003, "score_parts": {"breakout_extension": 5},
        "market_quote": {"asof_ts_ms": NOW - 20_000},
        "ai_consensus": {"status": "APPROVED_BY_GROQ", "single_reviewer_approval": True, "reviewer_id": "groq"},
    }
    value.update(overrides)
    return value

def gate(**kwargs):
    kwargs.setdefault("trades_today", 0)
    kwargs.setdefault("same_direction_positions", 0)
    kwargs.setdefault("daily_loss_pct", 0.0)
    kwargs.setdefault("now_ms", NOW)
    return evaluate_executor_gate(record(), **kwargs)

def test_executor_gate_approves_one_supervisor_demo():
    result = gate()
    assert result["approved"] is True
    assert result["daily_pacing"]["remaining_to_target"] == 3

def test_missing_position_evidence_blocks():
    result = evaluate_executor_gate(record(), trades_today=0, daily_loss_pct=0, now_ms=NOW)
    assert result["approved"] is False

def test_daily_pacing_cap_and_interval():
    assert daily_pacing(trades_today=6, minutes_since_last_entry=999, score=100)["allowed"] is False
    assert daily_pacing(trades_today=1, minutes_since_last_entry=10, score=100)["allowed"] is False
    assert daily_pacing(trades_today=3, minutes_since_last_entry=999, score=70)["allowed"] is False
    assert daily_pacing(trades_today=3, minutes_since_last_entry=999, score=85)["allowed"] is True

def test_groq_veto_shadow():
    result = evaluate_executor_gate(
        record(ai_consensus={}, ai_review={"status": "VETO"}),
        trades_today=0, same_direction_positions=0, daily_loss_pct=0, now_ms=NOW)
    assert result["approved"] is False
    assert result["shadow_trade_required"] is True
