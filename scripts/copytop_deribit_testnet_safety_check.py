"""Read-only reconciliation of Deribit Testnet and Turso after an interrupted copy cycle."""
from __future__ import annotations

import json
from decimal import Decimal

from crypto_super_radar.database import connect_database, storage_backend
from deribit_testnet_executor import DeribitTestnetExecutor


def main():
    if storage_backend() != "TURSO_CLOUD_SQLITE":
        raise RuntimeError("DURABLE_TURSO_STORAGE_REQUIRED")
    ex = DeribitTestnetExecutor(orders_enabled=False)
    try:
        ex.authenticate()
        currencies = ("BTC", "ETH", "USDC", "USDT")
        positions = []
        open_orders = []
        for currency in currencies:
            for kind in ("future", "option"):
                for p in ex.get_positions(currency, kind):
                    size = Decimal(str(p.get("size") or "0"))
                    if size:
                        positions.append({
                            "instrument_name": p.get("instrument_name"),
                            "currency": currency, "kind": kind,
                            "size": str(size), "direction": p.get("direction"),
                        })
            rows = ex._rpc("private/get_open_orders_by_currency",
                           {"currency": currency, "kind": "future"}, authenticated=True)
            if isinstance(rows, list):
                for row in rows:
                    open_orders.append({
                        "order_id": row.get("order_id"),
                        "instrument_name": row.get("instrument_name"),
                        "order_state": row.get("order_state"),
                        "amount": row.get("amount"),
                        "direction": row.get("direction"),
                    })
        conn = connect_database()
        try:
            tables = {r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()}
            meta = {}
            if "hl_mirror_meta" in tables:
                for row in conn.execute(
                    "SELECT key,value FROM hl_mirror_meta WHERE key IN "
                    "('stage2_copy_test_lock','stage2_copy_cycle_lock')"
                ).fetchall():
                    meta[row["key"]] = row["value"]
            journal_exists = "hl_deribit_execution_intents" in tables
            unresolved = []
            order_rows = []
            if journal_exists:
                unresolved = [dict(r) for r in conn.execute(
                    "SELECT intent_id,status,error_code,created_at,updated_at "
                    "FROM hl_deribit_execution_intents "
                    "WHERE status NOT IN ('COMPLETE','COMPLETE_RECOVERED') "
                    "ORDER BY created_at"
                ).fetchall()]
                if "hl_deribit_execution_orders" in tables:
                    for intent in unresolved:
                        order_rows.extend([dict(r) for r in conn.execute(
                            "SELECT intent_id,instrument_name,order_id,status,amount,reduce_only,filled_amount "
                            "FROM hl_deribit_execution_orders WHERE intent_id=?",
                            (intent["intent_id"],)
                        ).fetchall()])
            recent_runs = []
            if "hl_copy_test_runs" in tables:
                recent_runs = [dict(r) for r in conn.execute(
                    "SELECT run_key,status,updated_at FROM hl_copy_test_runs "
                    "ORDER BY created_at DESC LIMIT 10"
                ).fetchall()]
        finally:
            conn.close()

        result = {
            "status": "SAFE" if not positions and not open_orders and not any(meta.values()) and journal_exists and not unresolved and not any(r.get("status") == "RUNNING" for r in recent_runs) else "SAFE_HOLD",
            "storage_backend": storage_backend(),
            "deribit_positions": positions,
            "deribit_open_orders": open_orders,
            "turso_tables_present": sorted(tables),
            "execution_journal_table_present": journal_exists,
            "turso_locks": meta,
            "unresolved_execution_intents": unresolved,
            "unresolved_order_rows": order_rows,
            "recent_copy_test_runs": recent_runs,
            "order_submission_enabled": False,
        }
        print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
        if result["status"] != "SAFE":
            raise RuntimeError("POST_CANCELLATION_STATE_REQUIRES_MANUAL_RECONCILIATION")
    finally:
        ex.close()


if __name__ == "__main__":
    main()
