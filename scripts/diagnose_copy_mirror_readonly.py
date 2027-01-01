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
from decimal import Decimal, InvalidOperation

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
    """Read Testnet derivatives state; no order-management method is called."""
    positions_total = 0
    nonzero_positions = []
    open_orders_total = 0
    currencies = {}
    for currency in CURRENCIES:
        currency_snapshot = {}
        for kind in ("future", "option"):
            positions = executor.get_positions(currency=currency, kind=kind)
            open_orders = executor.get_open_orders(currency=currency, kind=kind)
            if not isinstance(positions, list) or not isinstance(open_orders, list):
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
                    nonzero.append({
                        "kind": kind,
                        "instrument_name": str(item.get("instrument_name") or ""),
                        "size": str(size),
                    })
            positions_total += len(positions)
            open_orders_total += len(open_orders)
            nonzero_positions.extend(nonzero)
            currency_snapshot[kind] = {
                "position_rows": len(positions),
                "nonzero_position_rows": len(nonzero),
                "open_order_rows": len(open_orders),
            }
        currencies[currency] = currency_snapshot
    return {
        "endpoint": "DERIBIT_TESTNET",
        "derivative_position_rows": positions_total,
        "nonzero_positions": nonzero_positions,
        "derivative_open_order_rows": open_orders_total,
        "currencies": currencies,
        "derivatives_flat_and_order_free": not nonzero_positions and open_orders_total == 0,
    }
