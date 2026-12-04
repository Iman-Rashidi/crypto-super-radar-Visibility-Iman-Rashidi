"""Deribit Testnet and Turso reconciliation; stale locks require verified HF inactivity."""
from __future__ import annotations
import json
import os
from decimal import Decimal
import requests
from crypto_super_radar.database import connect_database, storage_backend
from deribit_testnet_executor import DeribitTestnetExecutor
from independent_radar.deribit_journal import ensure_journal_tables, recover_stale_locks

HF_RUNTIME_URL = "https://huggingface.co/api/spaces/Iman121/crypto-super-radar-dashboard/runtime"

def hf_worker_inactive():
    """Only explicit STOPPED/PAUSED runtime states count as inactive; unknown is unsafe."""
    try:
        response = requests.get(HF_RUNTIME_URL, timeout=10)
        response.raise_for_status()
        payload = response.json()
        runtime = payload.get("runtime") if isinstance(payload.get("runtime"), dict) else payload
        stage = str(runtime.get("stage") or payload.get("stage") or "").upper()
        return stage in {"STOPPED", "PAUSED", "SCALED_TO_ZERO"}
    except Exception:
        return False

def main():
    if storage_backend() != "TURSO_CLOUD_SQLITE":
        raise RuntimeError("DURABLE_TURSO_STORAGE_REQUIRED")
    conn = connect_database()
    try:
        ensure_journal_tables(conn)
    finally:
        conn.close()

    ex = DeribitTestnetExecutor(orders_enabled=False)
    try:
        ex.authenticate()
        currencies = ("BTC", "ETH", "USDC", "USDT")
        positions, open_orders = [], []
        for currency in currencies:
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

        inactive = hf_worker_inactive()
        conn = connect_database()
        try:
            recovery = recover_stale_locks(conn, account_flat=not positions and not open_orders,
                                           worker_inactive=inactive,
                                           allow_legacy=os.getenv("ALLOW_LEGACY_LOCK_RECOVERY") == "1")
            tables = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            meta = {r["key"]:r["value"] for r in conn.execute(
                "SELECT key,value FROM hl_mirror_meta WHERE key IN "
                "('stage2_copy_test_lock','stage2_copy_cycle_lock')").fetchall()}
            unresolved = [dict(r) for r in conn.execute(
                "SELECT intent_id,status,error_code,created_at,updated_at FROM hl_deribit_execution_intents "
                "WHERE status NOT IN ('COMPLETE','COMPLETE_RECOVERED')").fetchall()]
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
            safe = (not positions and not open_orders and not any(meta.values()) and not unresolved
                    and not any(r.get("status")=="RUNNING" for r in recent_runs))
            result = {"status":"SAFE" if safe else "SAFE_HOLD",
                "storage_backend":storage_backend(),"deribit_positions":positions,
                "deribit_open_orders":open_orders,"turso_tables_present":sorted(tables),
                "execution_journal_table_present":"hl_deribit_execution_intents" in tables,
                "execution_orders_table_present":"hl_deribit_execution_orders" in tables,
                "turso_locks":meta,"lock_recovery":recovery,"hf_worker_inactive":inactive,"legacy_lock_recovery_enabled":os.getenv("ALLOW_LEGACY_LOCK_RECOVERY") == "1",
                "unresolved_execution_intents":unresolved,"unresolved_order_rows":order_rows,
                "recent_copy_test_runs":recent_runs,"order_submission_enabled":False}
            print(json.dumps(result,ensure_ascii=False,sort_keys=True),flush=True)
            if result["status"]!="SAFE":
                raise RuntimeError("POST_CANCELLATION_STATE_REQUIRES_MANUAL_RECONCILIATION")
        finally:
            conn.close()
    finally:
        ex.close()

if __name__ == "__main__":
    main()
