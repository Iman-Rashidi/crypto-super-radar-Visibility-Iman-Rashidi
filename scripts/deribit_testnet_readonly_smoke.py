"""Live authenticated read-only smoke test for Deribit Testnet.

This script never submits, edits, or cancels an order and never prints credentials
or account balances. It only authenticates and reads the BTC account summary.
"""
import os
import sys

from deribit_testnet_executor import DeribitTestnetExecutor, ORDERS_ENABLED


def main() -> int:
    if os.getenv("DERIBIT_TESTNET_ORDERS_ENABLED", "").strip().lower() != "false":
        print("DERIBIT_TESTNET_READ_ONLY_SMOKE=FAILED (orders flag must be false)")
        return 2
    if ORDERS_ENABLED is not False:
        print("DERIBIT_TESTNET_READ_ONLY_SMOKE=FAILED (adapter order lock is not false)")
        return 2
    if not os.getenv("DERIBIT_TESTNET_CLIENT_ID") or not os.getenv("DERIBIT_TESTNET_CLIENT_SECRET"):
        print("DERIBIT_TESTNET_READ_ONLY_SMOKE=FAILED (required GitHub Secrets are unavailable)")
        return 2

    executor = DeribitTestnetExecutor()
    try:
        auth = executor.authenticate()
        if auth.get("status") != "AUTHENTICATED_TESTNET":
            raise RuntimeError("DERIBIT_TESTNET_AUTH_NOT_CONFIRMED")
        summary = executor.account_summary("BTC")
        if not isinstance(summary, dict) or not summary:
            raise RuntimeError("DERIBIT_TESTNET_ACCOUNT_SUMMARY_INVALID")
        print("DERIBIT_TESTNET_AUTH=SUCCESS")
        print("DERIBIT_TESTNET_ACCOUNT_SUMMARY=READ_ONLY_SUCCESS")
        print("DERIBIT_TESTNET_ORDERS_ENABLED=false")
        return 0
    except Exception as exc:
        # Adapter exceptions contain sanitized error codes; never dump environment.
        print(f"DERIBIT_TESTNET_READ_ONLY_SMOKE=FAILED ({type(exc).__name__}: {exc})")
        return 1
    finally:
        executor.close()


if __name__ == "__main__":
    sys.exit(main())
