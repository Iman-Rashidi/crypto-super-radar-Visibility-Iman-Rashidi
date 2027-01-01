"""Read-only Motor 2 diagnostic for Turso journal and Deribit Testnet.

This module never constructs the copy mirror, never calls cycle/recovery code,
and never invokes any order, cancel, or close endpoint. It performs SELECT-only
journal inspection and read-only Deribit account queries.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone

from crypto_super_radar.database import connect_database
from deribit_testnet_executor import DeribitTestnetExecutor, TESTNET_WS_URL

CURRENCIES = ("BTC", "ETH", "USDC", "USDT")
LOCK_KEYS = ("stage2_copy_test_lock", "stage2_copy_cycle_lock")
TERMINAL_INTENT_STATUSES = (
    "COMPLETE", "COMPLETE_RECOVERED", "FAILED_NO_EXCHANGE_ORDER",
    "SKIPPED_BELOW_MIN", "UNSUPPORTED_AMOUNT_STEP",
)


def _table_names(conn):
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    return {str(row["name"] if hasattr(row, "keys") else row[0]) for row in rows}


def _columns(conn, table):
    rows = conn.execute("PRAGMA table_info(" + table + ")").fetchall()
    return {str(row["name"] if hasattr(row, "keys") else row[1]) for row in rows}


def _read_journal_snapshot(conn):
    """Read only existing journal structures; do not create or migrate anything."""
    tables = _table_names(conn)
    snapshot = {
        "read_only": True,
        "tables_present": {},
        "locks": {},
        "unresolved_intents": None,
        "intent_status_counts": {},
    }

    if "hl_mirror_meta" not in tables:
        snapshot["status"] = "SAFE_HOLD"
        snapshot["reason"] = "MIRROR_META_TABLE_MISSING"
        return snapshot

    meta_columns = _columns(conn, "hl_mirror_meta")
    if not {"key", "value"}.issubset(meta_columns):
        snapshot["status"] = "SAFE_HOLD"
        snapshot["reason"] = "MIRROR_META_SCHEMA_INVALID"
        return snapshot

    for key in LOCK_KEYS:
        row = conn.execute(
            "SELECT value FROM hl_mirror_meta WHERE key=?", (key,)
        ).fetchone()
        owner_present = bool(row and row["value"])
        lock = {"present": owner_present}
        if owner_present:
            lock["owner_id_redacted"] = True
        snapshot["locks"][key] = lock

    if "hl_deribit_lock_leases" in tables:
        lease_columns = _columns(conn, "hl_deribit_lock_leases")
        required = {"lock_key", "created_at_utc", "expires_at_utc", "updated_at_utc"}
        if required.issubset(lease_columns):
            for key in LOCK_KEYS:
                row = conn.execute(
                    "SELECT created_at_utc,expires_at_utc,updated_at_utc "
                    "FROM hl_deribit_lock_leases WHERE lock_key=?", (key,)
                ).fetchone()
                if row:
                    snapshot["locks"][key]["lease"] = {
                        "created_at_utc": row["created_at_utc"],
                        "expires_at_utc": row["expires_at_utc"],
                        "updated_at_utc": row["updated_at_utc"],
                    }
                else:
                    snapshot["locks"][key]["lease"] = None
        else:
            snapshot["locks_schema"] = "INVALID"
    else:
        snapshot["locks_schema"] = "LEASE_TABLE_MISSING"

    if "hl_deribit_execution_intents" in tables:
        columns = _columns(conn, "hl_deribit_execution_intents")
        if "status" in columns:
            rows = conn.execute(
                "SELECT status,COUNT(*) AS n FROM hl_deribit_execution_intents GROUP BY status"
            ).fetchall()
            counts = {
                str(row["status"]): int(row["n"])
                for row in rows
            }
            snapshot["intent_status_counts"] = counts
            terminal = set(TERMINAL_INTENT_STATUSES)
            snapshot["unresolved_intents"] = sum(
                count for status, count in counts.items() if status not in terminal
            )
        else:
            snapshot["unresolved_intents"] = "UNKNOWN_SCHEMA"
    else:
        snapshot["unresolved_intents"] = "JOURNAL_TABLE_MISSING"

    snapshot["tables_present"] = {
        name: name in tables for name in (
            "hl_mirror_meta", "hl_deribit_lock_leases",
            "hl_deribit_execution_intents", "hl_deribit_execution_orders",
            "hl_deribit_fills",
        )
    }
    active_locks = any(item.get("present") for item in snapshot["locks"].values())
    unresolved = snapshot["unresolved_intents"]
    if active_locks or unresolved != 0:
        snapshot["status"] = "SAFE_HOLD"
    else:
        snapshot["status"] = "READ_ONLY_SNAPSHOT_OK"
    return snapshot


def _read_exchange_snapshot(executor):
    """Read Testnet account state; no order-management method is called."""
    positions_total = 0
    nonzero_positions = []
    open_orders_total = 0
    currencies = {}
    for currency in CURRENCIES:
        positions = executor.get_positions(currency=currency, kind="future")
        open_orders = executor.get_open_orders(currency=currency, kind="future")
        if not isinstance(positions, list) or not isinstance(open_orders, list):
            raise RuntimeError("DERIBIT_READ_RESPONSE_INVALID")
        nonzero = [
            {
                "instrument_name": str(item.get("instrument_name") or ""),
                "size": str(item.get("size") or "0"),
            }
            for item in positions
            if isinstance(item, dict) and str(item.get("size") or "0") not in {"0", "0.0", "0E-8"}
        ]
        positions_total += len(positions)
        open_orders_total += len(open_orders)
        nonzero_positions.extend(nonzero)
        currencies[currency] = {
            "position_rows": len(positions),
            "nonzero_position_rows": len(nonzero),
            "open_order_rows": len(open_orders),
        }
    return {
        "endpoint": "DERIBIT_TESTNET",
        "positions_rows": positions_total,
        "nonzero_positions": nonzero_positions,
        "open_orders_rows": open_orders_total,
        "currencies": currencies,
        "account_flat_and_order_free": not nonzero_positions and open_orders_total == 0,
    }


def run_diagnostic():
    report = {
        "mode": "READ_ONLY_DIAGNOSTIC",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "order_submission_enabled": False,
        "copy_enabled": False,
        "mutations_performed": False,
        "database": {"status": "NOT_CHECKED"},
        "exchange": {"status": "NOT_CHECKED"},
    }

    url = os.getenv("TURSO_DATABASE_URL", "").strip()
    token = os.getenv("TURSO_AUTH_TOKEN", "").strip()
    if not url or not token:
        report["database"] = {
            "status": "SAFE_HOLD",
            "reason": "TURSO_CREDENTIALS_MISSING",
        }
    else:
        conn = None
        try:
            conn = connect_database(url=url, token=token)
            report["database"] = _read_journal_snapshot(conn)
        except Exception as exc:
            report["database"] = {
                "status": "SAFE_HOLD",
                "reason": "TURSO_READ_FAILED",
                "error_type": type(exc).__name__,
            }
        finally:
            if conn is not None:
                conn.close()

    client_id = os.getenv("DERIBIT_TESTNET_CLIENT_ID", "").strip()
    client_secret = os.getenv("DERIBIT_TESTNET_CLIENT_SECRET", "").strip()
    if "test.deribit.com" not in TESTNET_WS_URL:
        report["exchange"] = {
            "status": "SAFE_HOLD",
            "reason": "DERIBIT_ENDPOINT_NOT_TESTNET",
        }
    elif not client_id or not client_secret:
        report["exchange"] = {
            "status": "SAFE_HOLD",
            "reason": "DERIBIT_TESTNET_CREDENTIALS_MISSING",
        }
    else:
        executor = None
        try:
            executor = DeribitTestnetExecutor(
                client_id=client_id,
                client_secret=client_secret,
                orders_enabled=False,
            )
            if executor.orders_enabled:
                raise RuntimeError("READ_ONLY_ORDER_GATE_NOT_CLOSED")
            exchange = _read_exchange_snapshot(executor)
            exchange["status"] = (
                "READ_ONLY_ACCOUNT_FLAT"
                if exchange["account_flat_and_order_free"] else "SAFE_HOLD"
            )
            report["exchange"] = exchange
        except Exception as exc:
            report["exchange"] = {
                "status": "SAFE_HOLD",
                "reason": "DERIBIT_READ_FAILED",
                "error_type": type(exc).__name__,
            }
        finally:
            if executor is not None:
                executor.close()

    db_ok = report["database"].get("status") == "READ_ONLY_SNAPSHOT_OK"
    exchange_ok = report["exchange"].get("status") == "READ_ONLY_ACCOUNT_FLAT"
    report["overall_status"] = "DIAGNOSTIC_CLEAR_NO_ORDERS" if db_ok and exchange_ok else "SAFE_HOLD"
    return report


def main():
    report = run_diagnostic()
    print("MOTOR2_READ_ONLY_DIAGNOSTIC:" + json.dumps(
        report, ensure_ascii=False, sort_keys=True, default=str
    ), flush=True)
    return 0 if report["overall_status"] == "DIAGNOSTIC_CLEAR_NO_ORDERS" else 1


if __name__ == "__main__":
    sys.exit(main())
