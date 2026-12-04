"""One-off, smallest-allowed BTC perpetual round-trip on Deribit Testnet.

This script is not a copy-trading worker. It is an isolated execution-path test.
It refuses to start if a BTC-PERPETUAL position already exists.
"""
import os
import sys
import time
import uuid
from decimal import Decimal
from datetime import datetime, timezone
import json

from crypto_super_radar.database import connect_database, storage_backend
from deribit_testnet_executor import DeribitTestnetExecutor

STAGE9_RUN_KEY = "stage9-btc-perpetual-roundtrip-v1"
STAGE9_TABLE = "hl_deribit_testnet_roundtrips"


def ensure_stage9_journal(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_testnet_roundtrips(
        run_key TEXT PRIMARY KEY, run_id TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL, instrument_name TEXT NOT NULL,
        entry_order_id TEXT NOT NULL DEFAULT '', close_order_id TEXT NOT NULL DEFAULT '',
        entry_amount TEXT NOT NULL DEFAULT '0', entry_filled_amount TEXT NOT NULL DEFAULT '0',
        close_filled_amount TEXT NOT NULL DEFAULT '0', entry_notional_usd TEXT NOT NULL DEFAULT '0', started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, error_code TEXT NOT NULL DEFAULT '')""")
    conn.commit()


def update_stage9_journal(conn, run_key, **values):
    allowed = {"status", "entry_order_id", "close_order_id", "entry_amount",
               "entry_filled_amount", "close_filled_amount", "entry_notional_usd", "error_code"}
    if not values or not set(values).issubset(allowed):
        raise ValueError("STAGE9_JOURNAL_FIELDS_INVALID")
    values["updated_at"] = datetime.now(timezone.utc).isoformat()
    assignments = ",".join(f"{key}=?" for key in values)
    conn.execute(f"UPDATE {STAGE9_TABLE} SET {assignments} WHERE run_key=?",
                 (*values.values(), run_key))
    conn.commit()
    row = conn.execute(f"SELECT * FROM {STAGE9_TABLE} WHERE run_key=?",
                       (run_key,)).fetchone()
    if not row:
        raise RuntimeError("STAGE9_TURSO_WRITE_READBACK_MISSING")
    return row


def verify_stage9_readback(conn, run_key, entry_id, close_id):
    row = conn.execute(
        f"SELECT status,entry_order_id,close_order_id FROM {STAGE9_TABLE} WHERE run_key=?",
        (run_key,),
    ).fetchone()
    if (not row or row["status"] != "COMPLETE"
            or row["entry_order_id"] != entry_id
            or row["close_order_id"] != close_id):
        raise RuntimeError("STAGE9_TURSO_FINAL_READBACK_MISMATCH")
    return {"status": row["status"], "entry_order_id": row["entry_order_id"],
            "close_order_id": row["close_order_id"], "turso_readback": "VERIFIED"}

INSTRUMENT = "BTC-PERPETUAL"
CURRENCY = "BTC"


def dec(value):
    return Decimal(str(value or "0"))


def position_size(executor):
    position = executor.get_position(INSTRUMENT)
    if "size" not in position:
        raise RuntimeError("POSITION_SIZE_FIELD_MISSING")
    return dec(position["size"])


def wait_order(executor, order_id, timeout=20):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = executor.get_order_state(order_id)
        state = str(last.get("order_state", "")).lower()
        if state in {"filled", "cancelled", "rejected"}:
            return last
        time.sleep(1)
    return last or {}


def main():
    if os.getenv("DERIBIT_TESTNET_ORDERS_ENABLED", "").lower() != "true":
        print("ROUNDTRIP=BLOCKED (explicit Testnet order gate is false)")
        return 2
    if os.getenv("CONFIRM_TESTNET_ORDER", "") != "I_CONFIRM_TESTNET_ORDER":
        print("ROUNDTRIP=BLOCKED (manual confirmation input missing)")
        return 2
    if not os.getenv("DERIBIT_TESTNET_CLIENT_ID") or not os.getenv("DERIBIT_TESTNET_CLIENT_SECRET"):
        print("ROUNDTRIP=BLOCKED (Testnet credentials unavailable)")
        return 2

    if storage_backend() != "TURSO_CLOUD_SQLITE":
        print("ROUNDTRIP=BLOCKED (durable Turso journal is required)")
        return 2

    journal = connect_database()
    run_id = uuid.uuid4().hex
    started = datetime.now(timezone.utc).isoformat()
    try:
        ensure_stage9_journal(journal)
        # Fixed primary key prevents a second run, even after a failed attempt.
        journal.execute(
            f"INSERT INTO {STAGE9_TABLE} "
            "(run_key,run_id,status,instrument_name,started_at,updated_at) VALUES(?,?,?,?,?,?)",
            (STAGE9_RUN_KEY, run_id, "PREFLIGHT", INSTRUMENT, started, started),
        )
        journal.commit()
    except Exception:
        journal.close()
        print("ROUNDTRIP=BLOCKED (one-shot Turso lock already used or journal unavailable)")
        return 2

    executor = DeribitTestnetExecutor(
        instrument_map={"smoke-test": INSTRUMENT},
        orders_enabled=True,
    )
    opened = False
    entry_id = None
    close_id = None
    try:
        auth = executor.authenticate()
        if auth.get("status") != "AUTHENTICATED_TESTNET":
            raise RuntimeError("TESTNET_AUTH_NOT_CONFIRMED")

        # Never adopt or overwrite an existing user position or open order.
        if position_size(executor) != 0:
            raise RuntimeError("PREEXISTING_POSITION_DETECTED_ABORTED")
        open_orders = executor._rpc(
            "private/get_open_orders_by_currency",
            {"currency": CURRENCY, "kind": "future"},
            authenticated=True,
        )
        if not isinstance(open_orders, list):
            raise RuntimeError("OPEN_ORDERS_RESPONSE_INVALID")
        if any(row.get("instrument_name") == INSTRUMENT for row in open_orders):
            raise RuntimeError("PREEXISTING_OPEN_ORDER_DETECTED_ABORTED")

        account = executor.account_summary(CURRENCY)
        available = dec(account.get("available_funds"))
        if available <= 0:
            raise RuntimeError("NO_AVAILABLE_TESTNET_FUNDS")

        spec = executor.instrument_details(INSTRUMENT)
        validated = executor.validate_instrument_spec(spec)
        if validated.get("status") != "CONTRACT_METADATA_VALIDATED_NOT_ORDER_READY":
            raise RuntimeError("INSTRUMENT_METADATA_NOT_VALIDATED")
        if spec.get("state") != "open" or spec.get("is_active") is not True:
            raise RuntimeError("INSTRUMENT_NOT_ACTIVE")

        amount = dec(spec.get("min_trade_amount"))
        if amount <= 0:
            raise RuntimeError("INVALID_MINIMUM_ORDER_AMOUNT")
        entry_notional_usd = executor.order_notional_usd(INSTRUMENT, amount)
        if entry_notional_usd > Decimal("50"):
            raise RuntimeError("ENTRY_ORDER_USD_CAP_EXCEEDED")

        label = "csr-smoke-" + uuid.uuid4().hex[:16]
        # From this point onward, the script owns any newly observed position and
        # must attempt a reduce-only cleanup even if the RPC response is ambiguous.
        opened = True
        update_stage9_journal(journal, STAGE9_RUN_KEY, status="ENTRY_SUBMITTING",
                              entry_amount=str(amount), entry_notional_usd=str(entry_notional_usd))
        result = executor.submit_order(
            instrument_name=INSTRUMENT,
            side="buy",
            amount=amount,
            label=label,
        )
        order = result.get("order", result)
        entry_id = order.get("order_id")
        if not entry_id:
            raise RuntimeError("ENTRY_ORDER_ID_MISSING")
        print(f"ENTRY_ORDER_ID={entry_id}")
        update_stage9_journal(journal, STAGE9_RUN_KEY, status="ENTRY_SUBMITTED",
                              entry_order_id=str(entry_id))

        state = wait_order(executor, entry_id)
        if str(state.get("order_state", "")).lower() == "open":
            executor.cancel_order(entry_id)
            state = executor.get_order_state(entry_id)
        filled = dec(state.get("filled_amount"))
        if filled <= 0:
            if str(state.get("order_state", "")).lower() == "open":
                executor.cancel_order(entry_id)
            raise RuntimeError("ENTRY_NOT_FILLED")

        print(f"ENTRY_FILL=CONFIRMED amount={filled}")
        update_stage9_journal(journal, STAGE9_RUN_KEY, status="ENTRY_FILLED",
                              entry_filled_amount=str(filled))

        # Explicit reduce_only market exit: it cannot open/reverse exposure.
        close_result = executor.submit_order(
            instrument_name=INSTRUMENT,
            side="sell",
            amount=filled,
            label="csr-close-" + uuid.uuid4().hex[:16],
            reduce_only=True,
        )
        close_order = close_result.get("order", close_result)
        close_id = close_order.get("order_id")
        if not close_id:
            raise RuntimeError("CLOSE_ORDER_ID_MISSING")
        print(f"CLOSE_ORDER_ID={close_id}")
        update_stage9_journal(journal, STAGE9_RUN_KEY, status="EXIT_SUBMITTED",
                              close_order_id=str(close_id))
        close_state = wait_order(executor, close_id)
        if (str(close_state.get("order_state", "")).lower() != "filled"
                or dec(close_state.get("filled_amount")) < filled):
            raise RuntimeError("CLOSE_NOT_FILLED")

        deadline = time.time() + 20
        while time.time() < deadline:
            if position_size(executor) == 0:
                remaining = executor._rpc(
                    "private/get_open_orders_by_currency",
                    {"currency": CURRENCY, "kind": "future"},
                    authenticated=True,
                )
                if not isinstance(remaining, list):
                    raise RuntimeError("POST_CLOSE_OPEN_ORDERS_RESPONSE_INVALID")
                if any(row.get("instrument_name") == INSTRUMENT for row in remaining):
                    raise RuntimeError("POST_CLOSE_OPEN_ORDER_REMAINS")
                print("POSITION=FLAT_CONFIRMED")
                print("OPEN_ORDERS=ZERO_CONFIRMED")
                update_stage9_journal(journal, STAGE9_RUN_KEY, status="COMPLETE",
                                      close_filled_amount=str(dec(close_state.get("filled_amount"))))
                evidence = verify_stage9_readback(journal, STAGE9_RUN_KEY, entry_id, close_id)
                print("STAGE9_TURSO_EVIDENCE=" + json.dumps(evidence, sort_keys=True))
                print("ROUNDTRIP=SUCCESS_TESTNET_ONLY")
                return 0
            time.sleep(1)
        raise RuntimeError("POSITION_NOT_FLAT_AFTER_CLOSE")
    except Exception as exc:
        # Only attempt cleanup after this script has observed a zero starting position
        # and submitted its own entry order. Never close an unrelated pre-existing position.
        if opened:
            try:
                current = position_size(executor)
                if current != 0:
                    cleanup = executor.submit_order(
                        instrument_name=INSTRUMENT,
                        side="sell" if current > 0 else "buy",
                        amount=abs(current),
                        label="csr-cleanup-" + uuid.uuid4().hex[:16],
                        reduce_only=True,
                    )
                    cleanup_order = cleanup.get("order", cleanup)
                    cleanup_id = cleanup_order.get("order_id")
                    if cleanup_id:
                        print(f"CLEANUP_CLOSE_ORDER_ID={cleanup_id}")
                        cleanup_state = wait_order(executor, cleanup_id)
                        if str(cleanup_state.get("order_state", "")).lower() != "filled":
                            raise RuntimeError("CLEANUP_CLOSE_NOT_FILLED")
                    deadline = time.time() + 20
                    while time.time() < deadline and position_size(executor) != 0:
                        time.sleep(1)
            except Exception:
                print("CLEANUP=UNCONFIRMED_CHECK_DERIBIT_TESTNET_POSITION")
        try:
            update_stage9_journal(
                journal, STAGE9_RUN_KEY, status="FAILED", error_code=type(exc).__name__,
                **({"entry_order_id": str(entry_id)} if entry_id else {}),
                **({"close_order_id": str(close_id)} if close_id else {}),
            )
        except Exception:
            print("STAGE9_TURSO_FAILURE_READBACK=UNCONFIRMED")
        print(f"ROUNDTRIP=FAILED ({type(exc).__name__})")
        return 1
    finally:
        executor.close()
        journal.close()


if __name__ == "__main__":
    sys.exit(main())
