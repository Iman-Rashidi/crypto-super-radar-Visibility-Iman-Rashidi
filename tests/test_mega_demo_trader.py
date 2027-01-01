from crypto_super_radar.mega_demo_trader import (
    FAULT_REGISTRY, backtest_gate, closed_position_pnl, copy_trade_gate,
    decision_funnel, idempotency_key, lock_recovery_decision, scheduler_health)


def test_fault_registry_covers_notion_audit():
    assert len(FAULT_REGISTRY) >= 24
    assert len({f["id"] for f in FAULT_REGISTRY}) == len(FAULT_REGISTRY)


def test_lock_recovery_fail_closed():
    ok = lock_recovery_decision(lease_expired=True, worker_inactive_minutes=30,
        account_flat=True, open_orders=0, unresolved_intents=0)
    assert ok["recover_lock"] is True
    bad = lock_recovery_decision(lease_expired=True, worker_inactive_minutes=30,
        account_flat=False, open_orders=0, unresolved_intents=0)
    assert bad["recover_lock"] is False
    assert bad["status"] == "SAFE_HOLD_LOCK_AMBIGUOUS"


def test_scheduler_cron_only_on_default_branch():
    assert scheduler_health(branch="feature/x", default_branch="main",
        has_cron=True, heartbeat_age_seconds=10)["cron_effective"] is False
    assert scheduler_health(branch="main", default_branch="main",
        has_cron=True, heartbeat_age_seconds=10)["status"] == "SCHEDULER_OK"
    assert scheduler_health(branch="main", default_branch="main",
        has_cron=True, heartbeat_age_seconds=5000)["heartbeat_stale"] is True


def test_copy_gate_data_error_is_not_no_leader():
    r = copy_trade_gate(environment="testnet", data_error=True, eligible_leaders=0,
        open_positions=0, notional_usd=10, effective_leverage=1)
    assert r["status"] == "SAFE_HOLD_ON_DATA_ERROR" and r["approved"] is False
    r2 = copy_trade_gate(environment="testnet", data_error=False, eligible_leaders=1,
        open_positions=0, notional_usd=10, effective_leverage=1)
    assert "NO_ELIGIBLE_LEADER_MIN_2" in r2["hard_blocks"]
    r3 = copy_trade_gate(environment="testnet", data_error=False, eligible_leaders=3,
        open_positions=3, notional_usd=60, effective_leverage=4)
    assert {"MAX_3_POSITIONS", "NOTIONAL_ABOVE_50_USD",
            "EFFECTIVE_LEVERAGE_ABOVE_3X"} <= set(r3["hard_blocks"])
    assert copy_trade_gate(environment="live", data_error=False, eligible_leaders=5,
        open_positions=0, notional_usd=10, effective_leverage=1)["approved"] is False


def test_backtest_gate_never_enables_real_money():
    weak = backtest_gate(closed_trades=477, expectancy_usd=-0.2,
                         profit_factor=0.9, max_drawdown_pct=5)
    assert weak["evidence_ok"] is False and weak["real_money_enabled"] is False
    strong = backtest_gate(closed_trades=150, expectancy_usd=1.0,
                           profit_factor=1.4, max_drawdown_pct=5)
    assert strong["evidence_ok"] is True and strong["real_money_enabled"] is False


def test_pnl_from_closed_positions_only_and_funnel():
    r = closed_position_pnl([
        {"status": "CLOSED", "closed_pnl_usd": 10},
        {"status": "CLOSED", "closed_pnl_usd": -4},
        {"status": "OPEN", "closed_pnl_usd": 999}])
    assert r["closed_pnl_usd"] == 6 and r["wins"] == 1 and r["losses"] == 1
    f = decision_funnel(engine="motor1", scanned=5, data_ok=5, scored=2,
        supervisor_called=1, approved=1, submitted=0, filled=0)
    assert f["approved"] == 1 and f["filled"] == 0


def test_idempotency_key_stable_and_unique():
    a = idempotency_key(engine="m1", symbol="BTC-USDT", direction="LONG",
                        signal_id="s1", cycle_id="c1")
    b = idempotency_key(engine="m1", symbol="BTC-USDT", direction="LONG",
                        signal_id="s1", cycle_id="c1")
    c = idempotency_key(engine="m1", symbol="BTC-USDT", direction="LONG",
                        signal_id="s2", cycle_id="c1")
    assert a == b and a != c
