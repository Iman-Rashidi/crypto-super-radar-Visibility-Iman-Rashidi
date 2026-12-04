#!/usr/bin/env python3
"""Explicitly authorized, isolated BTC-PERPETUAL round-trip on Deribit TESTNET.

Uses only Python's standard library and the Deribit JSON-RPC HTTP API.
For inverse BTC perpetuals, Deribit's API amount is denominated in USD.
This script intentionally sends amount=10 directly; it does not divide by
contract_size. It refuses to touch a pre-existing position or open order.
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

API = "https://test.deribit.com/api/v2"
INSTRUMENT = "BTC-PERPETUAL"
AMOUNT_USD = Decimal("10")
SLEEP_SECONDS = 3
ARTIFACT_PATH = Path("demo_single_trade_result.json")


class DeribitError(RuntimeError):
    pass


class Client:
    def __init__(self) -> None:
        self._id = 0
        self._token: str | None = None

    def rpc(self, method: str, params: dict, authenticated: bool = False):
        self._id += 1
        headers = {"Content-Type": "application/json"}
        if authenticated:
            if not self._token:
                raise DeribitError("AUTH_TOKEN_MISSING")
            headers["Authorization"] = f"Bearer {self._token}"
        body = json.dumps({
            "jsonrpc": "2.0", "id": self._id, "method": method, "params": params
        }).encode()
        request = Request(f"{API}/{method}", data=body, headers=headers, method="POST")
        try:
            with urlopen(request, timeout=20) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read(2048).decode("utf-8", "replace")
            raise DeribitError(f"HTTP_{exc.code}: {detail[:1000]}") from None
        except (URLError, TimeoutError) as exc:
            raise DeribitError(f"NETWORK_OR_TIMEOUT: {type(exc).__name__}") from None
        if payload.get("error"):
            err = payload["error"]
            raise DeribitError(
                f"RPC_ERROR code={err.get('code')} message={str(err.get('message', ''))[:500]}"
            )
        if "result" not in payload:
            raise DeribitError("RPC_RESULT_MISSING")
        return payload["result"]

    def authenticate(self, client_id: str, client_secret: str) -> None:
        result = self.rpc("public/auth", {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        })
        token = result.get("access_token")
        if not token:
            raise DeribitError("AUTH_ACCESS_TOKEN_MISSING")
        self._token = token


def now():
    return datetime.now(timezone.utc).isoformat()


def dec(value) -> Decimal:
    return Decimal(str(value if value is not None else "0"))


def write_artifact(result: dict) -> None:
    ARTIFACT_PATH.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    print("RESULT_ARTIFACT=demo_single_trade_result.json", flush=True)


def main() -> int:
    result = {
        "environment": "DERIBIT_TESTNET",
        "api": API,
        "instrument": INSTRUMENT,
        "requested_amount": str(AMOUNT_USD),
        "requested_amount_unit": "USD (inverse contract API amount)",
        "started_at_utc": now(),
        "status": "STARTED",
    }
    client = Client()
    entry_submitted = False
    try:
        if os.getenv("CONFIRM_TESTNET_ORDER", "").lower() != "true":
            raise DeribitError("MANUAL_CONFIRMATION_REQUIRED")
        client_id = os.getenv("DERIBIT_TESTNET_CLIENT_ID", "")
        client_secret = os.getenv("DERIBIT_TESTNET_CLIENT_SECRET", "")
        if not client_id or not client_secret:
            raise DeribitError("TESTNET_CREDENTIALS_MISSING")

        # Public instrument metadata is read before authentication or trading.
        spec = client.rpc("public/get_instrument", {"instrument_name": INSTRUMENT})
        result["instrument_metadata"] = {
            key: spec.get(key) for key in (
                "instrument_name", "kind", "instrument_type", "is_active",
                "state", "contract_size", "min_trade_amount", "settlement_currency",
                "base_currency", "quote_currency", "tick_size"
            )
        }
        if spec.get("instrument_name") != INSTRUMENT:
            raise DeribitError("INSTRUMENT_METADATA_MISMATCH")
        if spec.get("kind") != "future" or spec.get("instrument_type") != "reversed":
            raise DeribitError("BTC_PERPETUAL_NOT_CONFIRMED_INVERSE")
        if spec.get("is_active") is not True or spec.get("state") != "open":
            raise DeribitError("INSTRUMENT_NOT_ACTIVE")
        minimum = dec(spec.get("min_trade_amount"))
        if minimum <= 0 or AMOUNT_USD < minimum:
            raise DeribitError("FIXED_10_USD_AMOUNT_BELOW_MINIMUM")
        result["amount_rule"] = "Inverse amount is passed directly in USD; contract_size is not a divisor."

        client.authenticate(client_id, client_secret)
        result["authenticated"] = True

        # Do not adopt or modify any position/order that predates this run.
        position = client.rpc("private/get_position", {
            "instrument_name": INSTRUMENT
        }, authenticated=True)
        if dec(position.get("size")) != 0:
            raise DeribitError("PREEXISTING_POSITION_DETECTED_ABORTED")
        open_orders = client.rpc("private/get_open_orders_by_instrument", {
            "instrument_name": INSTRUMENT
        }, authenticated=True)
        if open_orders:
            raise DeribitError("PREEXISTING_OPEN_ORDER_DETECTED_ABORTED")

        # BTC is the settlement/margin currency for the inverse BTC perpetual.
        # Deribit uses the account's existing BTC collateral automatically;
        # no balance value is passed as an order parameter.
        account = client.rpc("private/get_account_summary", {
            "currency": "BTC"
        }, authenticated=True)
        available_funds_btc = dec(account.get("available_funds"))
        result["btc_account"] = {
            "currency": account.get("currency", "BTC"),
            "available_funds_btc": str(available_funds_btc),
            "initial_margin_btc": str(dec(account.get("initial_margin"))),
            "maintenance_margin_btc": str(dec(account.get("maintenance_margin"))),
            "cross_collateral_enabled": account.get("cross_collateral_enabled"),
        }
        print(f"BTC_AVAILABLE_FUNDS={available_funds_btc}", flush=True)
        if available_funds_btc <= 0:
            raise DeribitError("NO_AVAILABLE_BTC_MARGIN_FUNDS")

        label = "demo10-open-" + uuid.uuid4().hex[:16]
        result["open_label"] = label
        entry_submitted = True
        opened = client.rpc("private/buy", {
            "instrument_name": INSTRUMENT,
            "amount": float(AMOUNT_USD),
            "type": "market",
            "label": label,
        }, authenticated=True)
        open_order = opened.get("order", opened)
        open_id = open_order.get("order_id")
        if not open_id:
            raise DeribitError("OPEN_ORDER_ID_MISSING_OR_AMBIGUOUS")
        result["open_order_id"] = open_id
        result["open_order_state_initial"] = open_order.get("order_state")
        print(f"open_order_id={open_id}", flush=True)

        time.sleep(SLEEP_SECONDS)
        position = client.rpc("private/get_position", {
            "instrument_name": INSTRUMENT
        }, authenticated=True)
        position_size = dec(position.get("size"))
        result["position_after_3_seconds"] = {
            "size": str(position_size),
            "direction": position.get("direction"),
        }
        if position_size == 0:
            raise DeribitError("NO_OPEN_POSITION_AFTER_ENTRY; NO_CLOSE_ORDER_SENT")
        direction = str(position.get("direction", "")).lower()
        if direction not in ("buy", "sell"):
            raise DeribitError("POSITION_DIRECTION_UNKNOWN; NO_CLOSE_ORDER_SENT")
        close_method = "private/sell" if direction == "buy" else "private/buy"
        close_label = "demo10-close-" + uuid.uuid4().hex[:16]
        closed = client.rpc(close_method, {
            "instrument_name": INSTRUMENT,
            "amount": float(abs(position_size)),
            "type": "market",
            "label": close_label,
            "reduce_only": True,
        }, authenticated=True)
        close_order = closed.get("order", closed)
        close_id = close_order.get("order_id")
        if not close_id:
            raise DeribitError("CLOSE_ORDER_ID_MISSING_OR_AMBIGUOUS")
        result["close_order_id"] = close_id
        result["close_order_state_initial"] = close_order.get("order_state")
        print(f"close_order_id={close_id}", flush=True)

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.rpc("private/get_position", {
                "instrument_name": INSTRUMENT
            }, authenticated=True)
            if dec(current.get("size")) == 0:
                remaining = client.rpc("private/get_open_orders_by_instrument", {
                    "instrument_name": INSTRUMENT
                }, authenticated=True)
                if not remaining:
                    result["status"] = "SUCCESS_POSITION_FLAT_AND_NO_OPEN_ORDERS"
                    result["final_position_size"] = "0"
                    return 0
                raise DeribitError("POSITION_FLAT_BUT_OPEN_ORDER_REMAINS")
            time.sleep(1)
        raise DeribitError("CLOSE_NOT_CONFIRMED_POSITION_NOT_FLAT")

    except Exception as exc:
        result["status"] = "FAILED"
        result["error"] = f"{type(exc).__name__}: {str(exc)[:1000]}"
        if entry_submitted:
            result["cleanup_note"] = (
                "No automatic retry or blind cleanup was attempted after an ambiguous "
                "entry/close response. Inspect Testnet position and open orders."
            )
        return_code = 1
    else:
        return_code = 0
    finally:
        result["finished_at_utc"] = now()
        write_artifact(result)
        print("ROUNDTRIP_RESULT=" + json.dumps(result, sort_keys=True), flush=True)
    return return_code


if __name__ == "__main__":
    sys.exit(main())
