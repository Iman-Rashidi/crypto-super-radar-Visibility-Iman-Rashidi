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
        summaries = executor.account_summaries()
        if not isinstance(summaries, list) or not summaries:
            raise RuntimeError("DERIBIT_TESTNET_ACCOUNT_SUMMARIES_INVALID")
        # Diagnostic metadata only: never print balances, equity, or credentials.
        currencies = sorted({str(row.get("currency") or "UNKNOWN").upper() for row in summaries if isinstance(row, dict)})
        cross_flags = sorted({str(row.get("cross_collateral_enabled", "MISSING")) for row in summaries if isinstance(row, dict)})
        supported = {"BTC", "ETH", "USDC", "USDT", "USD"}
        margin_fields = ("equity", "margin_balance", "available_funds", "initial_margin")
        unsupported_nonzero = []
        for row in summaries:
            if not isinstance(row, dict):
                continue
            currency = str(row.get("currency") or "UNKNOWN").upper()
            if currency in supported:
                continue
            values = [executor._decimal(row.get(key), key) for key in margin_fields if row.get(key) is not None]
            if any(value != 0 for value in values):
                unsupported_nonzero.append(currency)
        print("DERIBIT_ACCOUNT_SUMMARY_CURRENCIES=" + ",".join(currencies))
        print("DERIBIT_CROSS_COLLATERAL_FLAGS=" + ",".join(cross_flags))
        print("DERIBIT_UNSUPPORTED_NONZERO_CURRENCIES=" + ",".join(sorted(set(unsupported_nonzero))))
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
