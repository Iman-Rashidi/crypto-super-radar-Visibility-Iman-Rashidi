"""One-shot GitHub Actions worker for Hyperliquid -> Deribit Testnet copy mirror."""
# One-shot verification trigger: stale-lock recovery and stage diagnostics are active.
from __future__ import annotations
import json, os, sys
from datetime import datetime, timezone
from independent_radar.smart_wallet_mirror import SmartWalletMirror
from copytop_hyperliquid_mirror import CopyTopHyperliquidMirror
from deribit_testnet_executor import TESTNET_WS_URL

REQUIRED_ENV = ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN",
                "DERIBIT_TESTNET_CLIENT_ID", "DERIBIT_TESTNET_CLIENT_SECRET")
SUCCESS_STATUSES = {"MIRROR_CYCLE_COMPLETE", "BASELINE_RECORDED_NO_CHASE",
                    "MIRROR_ARMED_BASELINE_RECORDED_NO_CHASE", "NO_ELIGIBLE_HYPERLIQUID_TRADER_EXIT"}

def _persist_worker_state(mirror, result, worker_status):
    stamp = datetime.now(timezone.utc).isoformat()
    summary = mirror.summary()
    payloads = {
        "copy_worker_heartbeat_at": stamp,
        "copy_worker_status": worker_status,
        "copy_worker_last_result": json.dumps(result, ensure_ascii=False, sort_keys=True, default=str),
        "copy_worker_leader_decisions": json.dumps(summary.get("leader_decisions", []), ensure_ascii=False, sort_keys=True, default=str),
        "copy_worker_source": "GITHUB_ACTIONS_CRON",
        "copy_worker_interval_seconds": "300",
    }
    with mirror.db() as conn:
        for key, value in payloads.items():
            conn.execute("INSERT INTO hl_mirror_meta(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

def run_cycle():
    missing = [key for key in REQUIRED_ENV if not os.getenv(key, "").strip()]
    if missing:
        raise RuntimeError("REQUIRED_GITHUB_ACTION_SECRETS_MISSING:" + ",".join(missing))
    if os.getenv("DERIBIT_TESTNET_COPY_ENABLED", "").lower() != "true":
        raise RuntimeError("DERIBIT_TESTNET_COPY_GATE_CLOSED")
    if os.getenv("DERIBIT_TESTNET_ORDERS_ENABLED", "").lower() != "true":
        raise RuntimeError("DERIBIT_TESTNET_ORDER_GATE_CLOSED")
    if "test.deribit.com" not in TESTNET_WS_URL:
        raise RuntimeError("DERIBIT_ENDPOINT_NOT_TESTNET")
    store = SmartWalletMirror(require_turso=True)
    mirror = CopyTopHyperliquidMirror(store.path, require_durable_storage=True)
    if not mirror.execute_enabled or not mirror.executor.orders_enabled:
        raise RuntimeError(mirror.execution_gate_error or "DERIBIT_TESTNET_EXECUTION_NOT_ARMED")
    try:
        print("STAGE2_WORKER_CLEANUP_START", flush=True)
        cleanup = mirror.cleanup_synthetic_issue115_leader()
        print("STAGE2_WORKER_CLEANUP_DONE:" + str(cleanup.get("status")), flush=True)
        if cleanup.get("status") != "CLEANED":
            result = {"status": "SAFE_HOLD", "cleanup": cleanup, "orders_submitted": 0}
            _persist_worker_state(mirror, result, "SAFE_HOLD")
            return result
        print("STAGE2_WORKER_CYCLE_START", flush=True)
        cycle_result = mirror.cycle()
        print("STAGE2_WORKER_CYCLE_DONE:" + str(cycle_result.get("status")), flush=True)
        result = {"cleanup": cleanup, "cycle": cycle_result}
        cycle_status = str(cycle_result.get("status") or "")
        if cycle_status in SUCCESS_STATUSES: worker_status = "GITHUB_ACTIONS_ACTIVE"
        elif cycle_status.startswith("SAFE_HOLD"): worker_status = "SAFE_HOLD"
        else: worker_status = "ERROR"
        _persist_worker_state(mirror, result, worker_status)
        return result
    finally:
        mirror.executor.close()

def main():
    try:
        result = run_cycle()
        print("INDEPENDENT_RADAR_COPY_WORKER_RESULT:" +
              json.dumps(result, ensure_ascii=False, sort_keys=True, default=str), flush=True)
        status = str((result.get("cycle") or result).get("status") or "")
        return 0 if status in SUCCESS_STATUSES else 1
    except Exception as exc:
        safe = {"status": "ERROR", "error_type": type(exc).__name__, "reason": str(exc)[:240]}
        print("INDEPENDENT_RADAR_COPY_WORKER_RESULT:" +
              json.dumps(safe, ensure_ascii=False, sort_keys=True), flush=True)
        return 2

if __name__ == "__main__":
    sys.exit(main())
