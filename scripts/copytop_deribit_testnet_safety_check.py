"""Deribit Testnet and Turso reconciliation; stale locks require verified HF inactivity."""
from __future__ import annotations
import json
import os
from decimal import Decimal
import requests
from crypto_super_radar.database import connect_database, storage_backend
from deribit_testnet_executor import DeribitTestnetExecutor
from independent_radar.deribit_journal import (ensure_journal_tables, recover_stale_locks, worker_activity_snapshot, sanitize_error_text, reconcile_known_pre_submit_intent_and_release_test_lock)

HF_RUNTIME_URL = "https://huggingface.co/api/spaces/Iman121/crypto-super-radar-dashboard/runtime"
HF_APP_SOURCE_URL = "https://huggingface.co/spaces/Iman121/crypto-super-radar-dashboard/resolve/main/app.py"
READ_ONLY_APP_MARKERS = (
    "Free Gradio read-only view over the existing Turso database",
    "Every database statement issued here is a SELECT.",
    "No engine, scheduler,",
    "autopilot, exchange client, or order-submission module is imported.",
    'if not statement.startswith("select")',
)
FORBIDDEN_COPY_WORKER_MARKERS = (
    "copytop_hyperliquid_mirror",
    "DeribitTestnetExecutor",
    "start_background_copy_mirror",
    "private/buy",
    "private/sell",
)

def hf_worker_state():
    """Distinguish a running read-only dashboard process from a live copy worker."""
    try:
        response = requests.get(HF_RUNTIME_URL, timeout=10)
        response.raise_for_status()
        payload = response.json()
        runtime = payload.get("runtime") if isinstance(payload.get("runtime"), dict) else payload
        stage = str(runtime.get("stage") or payload.get("stage") or "").upper()
        status = str(runtime.get("status") or payload.get("status") or "").upper()
        runtime_inactive = stage in {"STOPPED", "PAUSED", "SCALED_TO_ZERO"}
        app_response = requests.get(HF_APP_SOURCE_URL, timeout=10)
        app_response.raise_for_status()
        app_source = app_response.text
        readonly_source_verified = (
            all(marker in app_source for marker in READ_ONLY_APP_MARKERS)
            and not any(marker in app_source for marker in FORBIDDEN_COPY_WORKER_MARKERS)
        )
        # A RUNNING Space is not itself a running copy worker. The deployed root
        # app must positively prove SELECT-only behavior and absence of the
        # exchange/mirror modules before a stale Turso heartbeat can count as
        # worker inactivity. Unknown runtime/source remains unsafe.
        copy_worker_inactive = runtime_inactive or (
            stage in {"RUNNING", "RUNNING_APP", "READY"} and readonly_source_verified
        )
        return {
            "inactive": copy_worker_inactive,
            "runtime_inactive": runtime_inactive,
            "copy_worker_inactive": copy_worker_inactive,
            "readonly_source_verified": readonly_source_verified,
            "stage": stage or "MISSING",
            "status": status or "MISSING",
            "http_status": response.status_code,
            "app_source_http_status": app_response.status_code,
            "state_keys": sorted(k for k in runtime.keys() if k in {"stage", "status", "hardware", "requested_hardware", "replicas"}),
        }
    except Exception as exc:
        return {"inactive": False, "runtime_inactive": False,
                "copy_worker_inactive": False, "readonly_source_verified": False,
                "stage": "UNKNOWN", "status": "UNKNOWN",
                "error_type": type(exc).__name__}

def progress(stage, **details):
    print(json.dumps({"stage": stage, **details}, ensure_ascii=False, sort_keys=True), flush=True)

def main():
    progress("SAFETY_START")
    if storage_backend() != "TURSO_CLOUD_SQLITE":
        raise RuntimeError("DURABLE_TURSO_STORAGE_REQUIRED")
    progress("TURSO_CONNECT_INITIAL_START")
    conn = connect_database()
    progress("TURSO_CONNECT_INITIAL_OK")
    try:
        ensure_journal_tables(conn)
        conn.commit()
        progress("JOURNAL_SCHEMA_READY")
    finally:
        conn.close()

    ex = DeribitTestnetExecutor(orders_enabled=False)
    try:
        progress("DERIBIT_AUTH_START")
        ex.authenticate()
        progress("DERIBIT_AUTH_OK")
        currencies = ("BTC", "ETH", "USDC", "USDT")
        positions, open_orders = [], []
        for currency in currencies:
            progress("DERIBIT_CURRENCY_START", currency=currency)
            for kind in ("future", "option"):
                for p in ex.get_positions(currency, kind):
                    size = Decimal(str(p.get("size") or "0"))
                    if size:
                        positions.append({"instrument_name":p.get("instrument_name"),"currency":currency,
                            "kind":kind,"size":str(size),"direction":p.get("direction")})
            rows = ex._rpc("private/get_open_orders_by_currency",
                {"currency":currency,"kind":"future"}, authenticated=True)
            if isinstance(rows, list):
                open_orders.extend({"order_id":r.get("order_id"),"instrument_name":r.get("instrument_name"),
                    "order_state":r.get("order_state"),"amount":r.get("amount"),
                    "direction":r.get("direction")} for r in rows)

        # Reconcile only the known pre-RPC margin-gate failure from Run #119.
        # The intent was created at 2026-12-04 17:29:20.352 UTC. Query a padded
        # five-minute window on both sides; do not infer safety from the old Run #101 window.
        history_start_ms = 1796405060000  # 2026-12-04 17:24:20 UTC
        history_end_ms = 1796405660000    # 2026-12-04 17:34:20 UTC
        instrument = "BTC-PERPETUAL"
        progress("DERIBIT_RUN119_HISTORY_START", instrument=instrument,
                 start_timestamp_ms=history_start_ms, end_timestamp_ms=history_end_ms)
        trade_payload = ex._rpc("private/get_user_trades_by_instrument_and_time", {
            "instrument_name": instrument, "start_timestamp": history_start_ms,
            "end_timestamp": history_end_ms, "count": 100, "sorting": "asc"
        }, authenticated=True)
        trades = trade_payload.get("trades", []) if isinstance(trade_payload, dict) else []
        order_payload = ex._rpc("private/get_order_history_by_instrument", {
            "instrument_name": instrument, "count": 100, "include_old": True,
            "include_unfilled": True
        }, authenticated=True)
        # Deribit order history may be returned as a result array; trade history
        # is an object containing a trades array. Unknown shapes remain unsafe.
        historical_orders = (order_payload if isinstance(order_payload, list)
                             else order_payload.get("orders", [])
                             if isinstance(order_payload, dict) else [])
        def row_timestamps(row):
            values = [row.get(k) for k in ("creation_timestamp", "last_update_timestamp", "timestamp")]
            parsed = []
            for value in values:
                if value is None:
                    continue
                try:
                    parsed.append(int(value))
                except (TypeError, ValueError):
                    return None
            return parsed or None
        def in_run_window(row):
            stamps = row_timestamps(row)
            return bool(stamps and any(history_start_ms <= stamp <= history_end_ms for stamp in stamps))
        run119_orders = [row for row in historical_orders if isinstance(row, dict) and in_run_window(row)]
        safe_trades = [{k: row.get(k) for k in ("trade_id", "order_id", "instrument_name",
                       "direction", "amount", "price", "timestamp", "liquidity")}
                       for row in trades if isinstance(row, dict)]
        safe_orders = [{k: row.get(k) for k in ("order_id", "instrument_name", "order_state",
                       "direction", "amount", "creation_timestamp", "last_update_timestamp",
                       "label", "order_type")}
                       for row in run119_orders]
        order_rows_valid = (isinstance(order_payload, list)
                            or (isinstance(order_payload, dict) and isinstance(order_payload.get("orders"), list)))
        all_order_rows_timestamped = all(
            isinstance(row, dict) and row_timestamps(row) is not None for row in historical_orders)
        all_trades_timestamped = all(
            isinstance(row, dict) and row.get("timestamp") is not None
            and str(row.get("timestamp")).isdigit() for row in trades)
        history_complete = (isinstance(trade_payload, dict) and isinstance(trade_payload.get("trades"), list)
                            and order_rows_valid and len(historical_orders) < 100
                            and isinstance(trades, list) and all_order_rows_timestamped
                            and all_trades_timestamped)
        history_empty = not safe_trades and not safe_orders
        progress("DERIBIT_RUN119_HISTORY_DONE", history_complete=history_complete,
                 history_empty=history_empty, trades_in_window=len(safe_trades),
                 orders_in_window=len(safe_orders),
                 order_history_rows_returned=len(historical_orders),
                 trades=safe_trades, orders=safe_orders)
        progress("DERIBIT_READONLY_SNAPSHOT_OK", positions=len(positions), open_orders=len(open_orders))
        progress("HF_RUNTIME_CHECK_START")
        hf_state = hf_worker_state()
        progress("HF_RUNTIME_CHECK_DONE", runtime_stage=hf_state.get("stage"), runtime_status=hf_state.get("status"), http_status=hf_state.get("http_status"), error_type=hf_state.get("error_type"), state_keys=hf_state.get("state_keys"))
        progress("TURSO_RECONNECT_START")
        conn = connect_database()
        progress("TURSO_RECONNECT_OK")
        try:
            activity = worker_activity_snapshot(conn)
            turso_inactive = bool(activity["inactive"])
            hf_copy_worker_inactive = bool(hf_state.get("copy_worker_inactive"))
            # Require both a stale durable heartbeat and proof that the deployed
            # Space is either stopped or a SELECT-only dashboard with no copy worker.
            inactive = turso_inactive and hf_copy_worker_inactive
            progress("WORKER_ACTIVITY_CHECK_DONE", worker_inactive=inactive,
                     turso_worker_inactive=turso_inactive,
                     hf_runtime_inactive=bool(hf_state.get("runtime_inactive")),
                     hf_copy_worker_inactive=hf_copy_worker_inactive,
                     readonly_source_verified=bool(hf_state.get("readonly_source_verified")),
                     last_activity_at=activity.get("last_activity_at"),
                     age_seconds=activity.get("age_seconds"),
                     stale_after_seconds=activity.get("stale_after_seconds"),
                     sources=activity.get("sources"), reason=activity.get("reason"))
            # This exact intent is known to have failed in the local margin gate
            # before Deribit's order RPC. Reconcile it only with complete empty
            # Run #119 history, a flat account, the exact completed-run lock owner,
            # its expired Turso lease, and no active cycle lease.
            target_intent_id = "f57b15d5ed5575ede98d3eae49c2878b22376a2e734c7840b8d932c030f45ff8"
            target_owner_id = "one-shot-copytop-47384898992-2"
            targeted_recovery = reconcile_known_pre_submit_intent_and_release_test_lock(
                conn, intent_id=target_intent_id,
                expected_error_code="DERIBIT_MARGIN_CURRENCY_UNSUPPORTED",
                expected_owner_id=target_owner_id,
                account_flat=not positions and not open_orders,
                history_complete=history_complete,
                history_empty=history_empty,
            )
            progress("RUN119_INTENT_RECONCILIATION", result=targeted_recovery)
            progress("TURSO_LOCK_RECOVERY_START")
            recovery = recover_stale_locks(conn, account_flat=not positions and not open_orders,
                                           worker_inactive=inactive,
                                           allow_legacy=os.getenv("ALLOW_LEGACY_LOCK_RECOVERY") == "1")
            if targeted_recovery.get("status") == "SAFE":
                recovery = {"status": "SAFE", "cleared": ["stage2_copy_test_lock"],
                            "held": [], "reason": "EXACT_EXPIRED_PRE_SUBMIT_LOCK_RECONCILED"}
            progress("TURSO_LOCK_RECOVERY_DONE", recovery=recovery)
            tables = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            meta = {r["key"]:r["value"] for r in conn.execute(
                "SELECT key,value FROM hl_mirror_meta WHERE key IN "
                "('stage2_copy_test_lock','stage2_copy_cycle_lock')").fetchall()}
            unresolved = [dict(r) for r in conn.execute(
                "SELECT intent_id,status,error_code,error_detail,created_at,updated_at FROM hl_deribit_execution_intents "
                "WHERE status NOT IN ('COMPLETE','COMPLETE_RECOVERED','FAILED_NO_EXCHANGE_ORDER','SKIPPED_BELOW_MIN','UNSUPPORTED_AMOUNT_STEP')").fetchall()]
            for intent in unresolved:
                intent["error_code"] = sanitize_error_text(intent.get("error_code"), limit=120)
                intent["error_detail"] = sanitize_error_text(intent.get("error_detail"))
            latest_failed_row = conn.execute("""SELECT intent_id,status,error_code,error_detail,created_at,updated_at
                FROM hl_deribit_execution_intents WHERE error_code<>''
                ORDER BY updated_at DESC LIMIT 1""").fetchone()
            latest_failed_intent = dict(latest_failed_row) if latest_failed_row else {}
            if latest_failed_intent:
                latest_failed_intent["error_code"] = sanitize_error_text(latest_failed_intent.get("error_code"), limit=120)
                latest_failed_intent["error_detail"] = sanitize_error_text(
                    latest_failed_intent.get("error_detail") or latest_failed_intent.get("error_code"))
            order_rows = []
            for intent in unresolved:
                order_rows.extend([dict(r) for r in conn.execute(
                    "SELECT intent_id,instrument_name,order_id,status,amount,reduce_only,filled_amount "
                    "FROM hl_deribit_execution_orders WHERE intent_id=?", (intent["intent_id"],)).fetchall()])
            recent_runs = []
            if "hl_copy_test_runs" in tables:
                recent_runs = [dict(r) for r in conn.execute(
                    "SELECT run_key,status,updated_at FROM hl_copy_test_runs "
                    "ORDER BY created_at DESC LIMIT 10").fetchall()]
            lock_leases = [dict(r) for r in conn.execute("SELECT lock_key,owner_id,created_at_utc,expires_at_utc,updated_at_utc FROM hl_deribit_lock_leases WHERE lock_key IN (?,?)", ("stage2_copy_test_lock","stage2_copy_cycle_lock")).fetchall()]
            progress("TURSO_LAST_FAILED_INTENT", latest_failed_intent=latest_failed_intent)
            progress("TURSO_READBACK_DONE", table_count=len(tables), unresolved_intents=unresolved,
                     latest_failed_intent=latest_failed_intent, unresolved_order_rows=order_rows,
                     recent_runs=recent_runs, locks=meta, lock_leases=lock_leases)
            safe = (not positions and not open_orders and not any(meta.values()) and not unresolved
                    and not any(r.get("status")=="RUNNING" for r in recent_runs))
            result = {"status":"SAFE" if safe else "SAFE_HOLD",
                "storage_backend":storage_backend(),"deribit_positions":positions,
                "deribit_open_orders":open_orders,"turso_tables_present":sorted(tables),
                "execution_journal_table_present":"hl_deribit_execution_intents" in tables,
                "execution_orders_table_present":"hl_deribit_execution_orders" in tables,
                "turso_locks":meta,"lock_recovery":recovery,"worker_inactive":inactive,"worker_activity":activity,"hf_runtime_state":hf_state,"legacy_lock_recovery_enabled":os.getenv("ALLOW_LEGACY_LOCK_RECOVERY") == "1",
                "unresolved_execution_intents":unresolved,"unresolved_order_rows":order_rows,
                "latest_failed_intent":latest_failed_intent,
                "recent_copy_test_runs":recent_runs,"order_submission_enabled":False}
            progress("SAFETY_RESULT", status=result["status"], worker_inactive=inactive, last_activity_at=activity.get("last_activity_at"), activity_age_seconds=activity.get("age_seconds"), locks=meta)
            if result["status"]!="SAFE":
                raise RuntimeError("POST_CANCELLATION_STATE_REQUIRES_MANUAL_RECONCILIATION")
            # Persist stale-lock recovery before reporting SAFE; closing a Turso connection
            # without commit can roll back the deletes while the in-transaction readback looks clean.
            conn.commit()
            progress("TURSO_RECOVERY_COMMITTED")
        finally:
            conn.close()
    finally:
        ex.close()

if __name__ == "__main__":
    main()
