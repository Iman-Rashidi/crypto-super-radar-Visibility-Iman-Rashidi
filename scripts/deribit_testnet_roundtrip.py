"""One-off, smallest-allowed BTC perpetual round-trip on Deribit Testnet.

This script is not a copy-trading worker. It is an isolated execution-path test.
It refuses to start if a BTC-PERPETUAL position already exists.
"""
import os
import sys
import time
import uuid
from decimal import Decimal

from deribit_testnet_executor import DeribitTestnetExecutor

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
        print(f"ROUNDTRIP=FAILED ({type(exc).__name__}: {exc})")
        return 1
    finally:
        executor.close()


if __name__ == "__main__":
    sys.exit(main())
