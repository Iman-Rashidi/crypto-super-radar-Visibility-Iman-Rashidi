"""Read-only Motor 2 journal and Deribit Testnet diagnostic.

Only SELECT/PRAGMA statements and read-only Deribit account methods are used.
No mirror constructor, cycle, lock recovery, order, cancel, or close method.
"""
from __future__ import annotations
import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from crypto_super_radar.database import connect_database
from deribit_testnet_executor import DeribitTestnetExecutor, TESTNET_WS_URL

CURRENCIES = ("BTC", "ETH", "USDC", "USDT")
MAX_POSITIONS = 3
LOCK_KEYS = ("stage2_copy_test_lock", "stage2_copy_cycle_lock")
TERMINAL = {
    "COMPLETE", "COMPLETE_RECOVERED", "FAILED_NO_EXCHANGE_ORDER",
    "SKIPPED_BELOW_MIN", "UNSUPPORTED_AMOUNT_STEP",
}


def _table_names(conn):
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(row["name"] if hasattr(row, "keys") else row[0]) for row in rows}


def _columns(conn, table):
    rows = conn.execute("PRAGMA table_info(" + table + ")").fetchall()
    return {str(row["name"] if hasattr(row, "keys") else row[1]) for row in rows}


def _read_journal_snapshot(conn):
    tables = _table_names(conn)
    out = {"read_only": True, "locks": {}, "tables_present": {}}
    if "hl_mirror_meta" not in tables:
        return {**out, "status": "SAFE_HOLD", "reason": "MIRROR_META_TABLE_MISSING"}
    if not {"key", "value"}.issubset(_columns(conn, "hl_mirror_meta")):
        return {**out, "status": "SAFE_HOLD", "reason": "MIRROR_META_SCHEMA_INVALID"}

    for key in LOCK_KEYS:
        row = conn.execute("SELECT value FROM hl_mirror_meta WHERE key=?", (key,)).fetchone()
        lock = {"present": bool(row and row["value"])}
        if lock["present"]:
            lock["owner_id_redacted"] = True
        out["locks"][key] = lock

    lease_table_ok = "hl_deribit_lock_leases" in tables
    if lease_table_ok:
        required = {"lock_key", "created_at_utc", "expires_at_utc", "updated_at_utc"}
        lease_table_ok = required.issubset(_columns(conn, "hl_deribit_lock_leases"))
    if lease_table_ok:
        for key in LOCK_KEYS:
            row = conn.execute(
                "SELECT created_at_utc,expires_at_utc,updated_at_utc "
                "FROM hl_deribit_lock_leases WHERE lock_key=?", (key,)
            ).fetchone()
            out["locks"][key]["lease"] = (
                {name: row[name] for name in
                 ("created_at_utc", "expires_at_utc", "updated_at_utc")}
                if row else None
            )
    else:
        out["locks_schema"] = "MISSING_OR_INVALID"

    unresolved = None
    if "hl_deribit_execution_intents" in tables and "status" in _columns(conn, "hl_deribit_execution_intents"):
        rows = conn.execute(
            "SELECT status,COUNT(*) AS n FROM hl_deribit_execution_intents GROUP BY status"
        ).fetchall()
        counts = {str(row["status"]): int(row["n"]) for row in rows}
        out["intent_status_counts"] = counts
        unresolved = sum(n for status, n in counts.items() if status not in TERMINAL)
    out["unresolved_intents"] = unresolved
    for name in ("hl_mirror_meta", "hl_deribit_lock_leases",
                 "hl_deribit_execution_intents", "hl_deribit_execution_orders",
                 "hl_deribit_fills"):
        out["tables_present"][name] = name in tables

    schema_complete = all(out["tables_present"].values())
    active_lock = any(item["present"] for item in out["locks"].values())
    if active_lock or not schema_complete or not lease_table_ok or unresolved is None or unresolved != 0:
        out["status"] = "SAFE_HOLD"
        if not schema_complete:
            out["reason"] = "JOURNAL_SCHEMA_INCOMPLETE"
    else:
        out["status"] = "READ_ONLY_SNAPSHOT_OK"
    return out


def _read_exchange_snapshot(executor):
    positions_total = 0
    open_orders_total = 0
    nonzero_positions = []
    by_currency = {}
    for currency in CURRENCIES:
        by_kind = {}
        for kind in ("future", "option"):
            positions = executor.get_positions(currency=currency, kind=kind)
            orders = executor.get_open_orders(currency=currency, kind=kind)
            if not isinstance(positions, list) or not isinstance(orders, list):
                raise RuntimeError("DERIBIT_READ_RESPONSE_INVALID")
            nonzero = []
            for item in positions:
                if not isinstance(item, dict):
                    raise RuntimeError("DERIBIT_POSITION_ROW_INVALID")
                try:
                    size = Decimal(str(item.get("size") or "0"))
                except (InvalidOperation, TypeError, ValueError):
                    raise RuntimeError("DERIBIT_POSITION_SIZE_INVALID")
                if not size.is_finite():
                    raise RuntimeError("DERIBIT_POSITION_SIZE_INVALID")
                if size != 0:
                    nonzero.append({"kind": kind,
                                    "instrument_name": str(item.get("instrument_name") or ""),
                                    "size": str(size)})
            positions_total += len(positions)
            open_orders_total += len(orders)
            nonzero_positions.extend(nonzero)
            by_kind[kind] = {"position_rows": len(positions),
                             "nonzero_position_rows": len(nonzero),
                             "open_order_rows": len(orders)}
        by_currency[currency] = by_kind
    return {
        "endpoint": "DERIBIT_TESTNET",
        "derivative_position_rows": positions_total,
        "nonzero_positions": nonzero_positions, "max_positions": MAX_POSITIONS, "position_limit_exceeded": len(nonzero_positions) > MAX_POSITIONS,
        "derivative_open_order_rows": open_orders_total,
        "currencies": by_currency,
        "derivatives_flat_and_order_free": not nonzero_positions and open_orders_total == 0,
    }


def run_diagnostic():
    report = {
        "mode": "READ_ONLY_DIAGNOSTIC",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "copy_enabled": False,
        "order_submission_enabled": False,
        "mutations_performed": False,
        "database": {"status": "NOT_CHECKED"},
        "exchange": {"status": "NOT_CHECKED"},
    }
    url = os.getenv("TURSO_DATABASE_URL", "").strip()
    token = os.getenv("TURSO_AUTH_TOKEN", "").strip()
    if not url or not token:
        report["database"] = {"status": "SAFE_HOLD", "reason": "TURSO_CREDENTIALS_MISSING"}
    else:
        conn = None
        try:
            conn = connect_database(url=url, token=token)
            report["database"] = _read_journal_snapshot(conn)
        except Exception as exc:
            report["database"] = {"status": "SAFE_HOLD", "reason": "TURSO_READ_FAILED",
                                  "error_type": type(exc).__name__}
        finally:
            if conn is not None:
                conn.close()

    client_id = os.getenv("DERIBIT_TESTNET_CLIENT_ID", "").strip()
    client_secret = os.getenv("DERIBIT_TESTNET_CLIENT_SECRET", "").strip()
    if "test.deribit.com" not in TESTNET_WS_URL:
        report["exchange"] = {"status": "SAFE_HOLD", "reason": "DERIBIT_ENDPOINT_NOT_TESTNET"}
    elif not client_id or not client_secret:
        report["exchange"] = {"status": "SAFE_HOLD", "reason": "DERIBIT_TESTNET_CREDENTIALS_MISSING"}
    else:
        executor = None
        try:
            executor = DeribitTestnetExecutor(
                client_id=client_id, client_secret=client_secret, orders_enabled=False
            )
            if executor.orders_enabled:
                raise RuntimeError("READ_ONLY_ORDER_GATE_NOT_CLOSED")
            exchange = _read_exchange_snapshot(executor)
            exchange["status"] = (
                "READ_ONLY_DERIVATIVES_FLAT"
                if exchange["derivatives_flat_and_order_free"] else "SAFE_HOLD"
            )
            report["exchange"] = exchange
        except Exception as exc:
            report["exchange"] = {"status": "SAFE_HOLD", "reason": "DERIBIT_READ_FAILED",
                                  "error_type": type(exc).__name__}
        finally:
            if executor is not None:
                executor.close()

    db_ok = report["database"].get("status") == "READ_ONLY_SNAPSHOT_OK"
    exchange_ok = report["exchange"].get("status") == "READ_ONLY_DERIVATIVES_FLAT"
    report["overall_status"] = (
        "DIAGNOSTIC_CLEAR_NO_ORDERS" if db_ok and exchange_ok else "SAFE_HOLD"
    )
    return report


def main():
    report = run_diagnostic()
    print("MOTOR2_READ_ONLY_DIAGNOSTIC:" + json.dumps(
        report, ensure_ascii=False, sort_keys=True, default=str
    ), flush=True)
    return 0 if report["overall_status"] == "DIAGNOSTIC_CLEAR_NO_ORDERS" else 1


if __name__ == "__main__":
    sys.exit(main())
