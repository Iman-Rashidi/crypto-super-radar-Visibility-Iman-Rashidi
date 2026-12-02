"""Fail-closed Deribit Testnet adapter with explicitly gated order execution.

The adapter is hard-pinned to Deribit Testnet. Order submission is disabled unless
DERIBIT_TESTNET_ORDERS_ENABLED=true is explicitly set for a one-off approved test.
"""
from __future__ import annotations

import json
import os
import time
from decimal import Decimal, InvalidOperation
from typing import Any

TESTNET_WS_URL = "wss://test.deribit.com/ws/api/v2"
ORDERS_ENABLED = False  # Safe default; runtime opt-in is checked per instance.


class DeribitTestnetExecutor:
    def __init__(self, *, ws_connect=None, client_id=None, client_secret=None,
                 instrument_map=None, orders_enabled=None,
                 max_order_usd="50", copy_multiplier="0.25"):
        self.ws_connect = ws_connect
        self.client_id = client_id if client_id is not None else os.getenv("DERIBIT_TESTNET_CLIENT_ID", "")
        self.client_secret = client_secret if client_secret is not None else os.getenv("DERIBIT_TESTNET_CLIENT_SECRET", "")
        default_map = {
            "BTC": "BTC-PERPETUAL",
            "ETH": "ETH-PERPETUAL",
            "SOL": "SOL_USDC-PERPETUAL",
            "XRP": "XRP_USDC-PERPETUAL",
        }
        configured_map = json.loads(os.getenv("DERIBIT_TESTNET_INSTRUMENT_MAP_JSON", "{}"))
        self.instrument_map = instrument_map if instrument_map is not None else {**default_map, **configured_map}
        self.max_order_usd = self._decimal(max_order_usd, "max_order_usd")
        self.copy_multiplier = self._decimal(copy_multiplier, "copy_multiplier")
        if self.max_order_usd <= 0 or self.copy_multiplier <= 0 or self.copy_multiplier > 1:
            raise ValueError("invalid copy sizing limits")
        self.orders_enabled = (
            str(os.getenv("DERIBIT_TESTNET_ORDERS_ENABLED", "")).lower() == "true"
            if orders_enabled is None else bool(orders_enabled)
        )
        self._access_token = ""
        self._token_expires_at = 0.0
        self._rpc_id = 0
        self._ws = None

    @staticmethod
    def _decimal(value, name):
        try:
            result = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError(f"{name} must be a finite decimal")
        if not result.is_finite():
            raise ValueError(f"{name} must be a finite decimal")
        return result

    def _connect(self):
        if self.ws_connect:
            return self.ws_connect(TESTNET_WS_URL, open_timeout=10, close_timeout=5)
        from websockets.sync.client import connect
        return connect(TESTNET_WS_URL, open_timeout=10, close_timeout=5)

    def _get_ws(self):
        if self._ws is None:
            self._ws = self._connect()
        return self._ws

    def close(self):
        if self._ws is not None:
            try:
                self._ws.close()
            finally:
                self._ws = None
                self._access_token = ""
                self._token_expires_at = 0.0

    def _rpc(self, method: str, params: dict[str, Any] | None = None, *, authenticated=False):
        if not method or not (method.startswith("public/") or method.startswith("private/")):
            raise ValueError("unsupported Deribit method")
        payload = dict(params or {})
        if authenticated:
            self._ensure_token()
            payload["access_token"] = self._access_token
        self._rpc_id += 1
        request = {"jsonrpc": "2.0", "id": self._rpc_id, "method": method, "params": payload}
        ws = self._get_ws()
        ws.send(json.dumps(request, separators=(",", ":")))
        response = json.loads(ws.recv())
        if response.get("id") != self._rpc_id:
            raise RuntimeError("DERIBIT_RESPONSE_ID_MISMATCH")
        if response.get("error"):
            error = response["error"]
            code = error.get("code", "UNKNOWN") if isinstance(error, dict) else "UNKNOWN"
            raise RuntimeError(f"DERIBIT_API_REJECTED_{code}")
        if "result" not in response:
            raise RuntimeError("DERIBIT_MALFORMED_RESPONSE")
        return response["result"]

    def authenticate(self):
        if not self.client_id or not self.client_secret:
            raise RuntimeError("DERIBIT_TESTNET_CREDENTIALS_MISSING")
        result = self._rpc("public/auth", {
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        })
        token = result.get("access_token")
        expires = int(result.get("expires_in", 0))
        if not token or expires <= 0:
            raise RuntimeError("DERIBIT_AUTH_RESPONSE_INVALID")
        self._access_token = str(token)
        self._token_expires_at = time.time() + max(0, expires - 30)
        return {"status": "AUTHENTICATED_TESTNET", "expires_in": expires,
                "scope": result.get("scope", "")}

    def _ensure_token(self):
        if not self._access_token or time.time() >= self._token_expires_at:
            self.authenticate()

    def account_summary(self, currency="BTC"):
        if currency not in {"BTC", "ETH", "USDC", "USDT"}:
            raise ValueError("unsupported account currency")
        return self._rpc("private/get_account_summary", {"currency": currency}, authenticated=True)

    def instruments(self, currency="BTC", kind="future"):
        if currency not in {"BTC", "ETH", "USDC", "USDT"} or kind not in {"future", "option", "spot"}:
            raise ValueError("unsupported instrument query")
        return self._rpc("public/get_instruments", {
            "currency": currency, "kind": kind, "expired": False,
        })

    def _require_allowlisted_instrument(self, instrument_name):
        if not instrument_name or instrument_name not in set(self.instrument_map.values()):
            raise ValueError("instrument is not explicitly allowlisted")

    def instrument_details(self, instrument_name):
        self._require_allowlisted_instrument(instrument_name)
        result = self._rpc("public/get_instrument", {"instrument_name": instrument_name})
        if not isinstance(result, dict):
            raise RuntimeError("DERIBIT_INSTRUMENT_RESPONSE_INVALID")
        return result

    def order_book(self, instrument_name, depth=5):
        self._require_allowlisted_instrument(instrument_name)
        if depth not in {1, 5, 10, 20, 50}:
            raise ValueError("unsupported order book depth")
        return self._rpc("public/get_order_book", {"instrument_name": instrument_name, "depth": depth})

    def ticker(self, instrument_name):
        self._require_allowlisted_instrument(instrument_name)
        return self._rpc("public/ticker", {"instrument_name": instrument_name})

    def get_position(self, instrument_name):
        self._require_allowlisted_instrument(instrument_name)
        result = self._rpc("private/get_position", {"instrument_name": instrument_name}, authenticated=True)
        if not isinstance(result, dict):
            raise RuntimeError("DERIBIT_POSITION_RESPONSE_INVALID")
        return result

    def get_order_state(self, order_id):
        if not order_id:
            raise ValueError("order_id is required")
        return self._rpc("private/get_order_state", {"order_id": str(order_id)}, authenticated=True)

    def get_user_trades_by_order(self, order_id):
        if not order_id:
            raise ValueError("order_id is required")
        result = self._rpc("private/get_user_trades_by_order", {
            "order_id": str(order_id),
        }, authenticated=True)
        if not isinstance(result, dict) or not isinstance(result.get("trades"), list):
            raise RuntimeError("DERIBIT_USER_TRADES_RESPONSE_INVALID")
        return result["trades"]

    def amount_for_usd(self, symbol, notional_usd):
        """Convert a USD cap into the instrument's native amount without rounding up."""
        key = str(symbol or "").upper()
        instrument = str(self.instrument_map.get(key, "")).strip()
        self._require_allowlisted_instrument(instrument)
        details = self.instrument_details(instrument)
        if details.get("state") != "open" or details.get("is_active") is not True:
            raise RuntimeError("DERIBIT_INSTRUMENT_NOT_TRADABLE")
        amount_type = str(details.get("instrument_type") or details.get("future_type") or "").lower()
        contract_size = self._decimal(details.get("contract_size"), "contract_size")
        minimum = self._decimal(details.get("min_trade_amount"), "min_trade_amount")
        if amount_type not in {"reversed", "linear"} or contract_size <= 0 or minimum <= 0:
            raise RuntimeError("DERIBIT_CONTRACT_METADATA_UNSUPPORTED")
        quote = self.ticker(instrument)
        price = self._decimal(quote.get("mark_price") or quote.get("last_price"), "mark_price")
        notional = self._decimal(notional_usd, "notional_usd")
        if price <= 0 or notional <= 0:
            raise ValueError("positive price and notional are required")
        raw = notional if amount_type == "reversed" else notional / price
        amount = (raw / contract_size).to_integral_value(rounding=__import__("decimal").ROUND_DOWN) * contract_size
        if amount < minimum:
            raise ValueError("DERIBIT_ORDER_BELOW_MINIMUM")
        actual_usd = amount if amount_type == "reversed" else amount * price
        if actual_usd > notional:
            raise RuntimeError("DERIBIT_AMOUNT_ROUNDED_ABOVE_USD_CAP")
        return amount

    def submit_order(self, *args, instrument_name=None, side=None, amount=None, label=None, reduce_only=False):
        """Submit a market order only when the explicit Testnet runtime gate is enabled."""
        if not self.orders_enabled:
            raise RuntimeError("ORDER_SUBMISSION_LOCKED: set DERIBIT_TESTNET_ORDERS_ENABLED=true for an explicitly approved Testnet run")
        if args:
            if len(args) != 1 or not isinstance(args[0], dict):
                raise ValueError("submit_order expects keyword fields or one order dictionary")
            order = args[0]
            instrument_name = order.get("instrument_name", instrument_name)
            side = order.get("side", side)
            amount = order.get("amount", amount)
            label = order.get("label", label)
            reduce_only = order.get("reduce_only", reduce_only)
        self._require_allowlisted_instrument(instrument_name)
        side = str(side).lower()
        if side not in {"buy", "sell"}:
            raise ValueError("side must be buy or sell")
        amount = self._decimal(amount, "amount")
        if amount <= 0 or not label or len(str(label)) > 64:
            raise ValueError("invalid order amount or label")
        return self._rpc(f"private/{side}", {
            "instrument_name": instrument_name,
            "amount": float(amount),
            "type": "market",
            "label": str(label),
            **({"reduce_only": True} if reduce_only else {}),
        }, authenticated=True)

    def cancel_order(self, order_id):
        if not order_id:
            raise ValueError("order_id is required")
        return self._rpc("private/cancel", {"order_id": str(order_id)}, authenticated=True)

    def close_position(self, instrument_name):
        """Close only the named instrument using Deribit's reduce-only close endpoint."""
        if not self.orders_enabled:
            raise RuntimeError("ORDER_SUBMISSION_LOCKED")
        self._require_allowlisted_instrument(instrument_name)
        return self._rpc("private/close_position", {
            "instrument_name": instrument_name,
            "type": "market",
        }, authenticated=True)

    def prepare_order_preview(self, fill):
        """Compatibility preview for verified on-chain fills; never submits an order."""
        if str(fill.get("status", "")).upper() != "VERIFIED":
            return {"status": "PENDING_UNVERIFIED_RECEIPT"}
        required = ("chain", "tx_hash", "wallet", "token_address", "side", "quantity", "execution_price")
        if any(not fill.get(key) for key in required):
            return {"status": "PENDING_INCOMPLETE_VERIFIED_FILL"}
        side = str(fill["side"]).lower()
        if side not in {"buy", "sell"}:
            return {"status": "REJECTED_INVALID_SIDE"}
        key = f"{str(fill['chain']).lower()}:{str(fill['token_address']).lower()}"
        instrument = str(self.instrument_map.get(key, "")).strip()
        if not instrument:
            return {"status": "PENDING_NO_EXPLICIT_INSTRUMENT_MAPPING"}
        quantity = self._decimal(fill["quantity"], "quantity")
        price = self._decimal(fill["execution_price"], "execution_price")
        if quantity <= 0 or price <= 0:
            return {"status": "REJECTED_INVALID_FILL_VALUES"}
        source_notional = quantity * price
        allocation = min(self.max_order_usd, source_notional * self.copy_multiplier)
        if allocation <= 0:
            return {"status": "REJECTED_ZERO_ALLOCATION"}
        return {
            "status": "PREVIEW_ONLY_NOT_SUBMITTED",
            "instrument_name": instrument,
            "side": side,
            "source_notional_usd": str(source_notional),
            "copy_allocation_usd": str(allocation),
            "copy_multiplier": str(self.copy_multiplier),
            "max_order_usd": str(self.max_order_usd),
            "tx_hash": str(fill["tx_hash"]).lower(),
            "wallet": str(fill["wallet"]).lower(),
            "requires_contract_size_validation": True,
            "order_submitted": False,
        }

    def tradable_instruments(self, currency="BTC"):
        rows = self.instruments(currency=currency, kind="future")
        if not isinstance(rows, list):
            raise RuntimeError("DERIBIT_INSTRUMENT_LIST_INVALID")
        return [self.validate_instrument_spec(row) for row in rows
                if self.validate_instrument_spec(row).get("status") == "CONTRACT_METADATA_VALIDATED_NOT_ORDER_READY"]

    @staticmethod
    def validate_instrument_spec(spec):
        if not isinstance(spec, dict):
            return {"status": "REJECTED_INVALID_INSTRUMENT_SPEC"}
        required = ("instrument_name", "kind", "state", "is_active",
                    "instrument_type", "contract_size", "min_trade_amount", "tick_size")
        if any(key not in spec or spec[key] is None for key in required):
            return {"status": "PENDING_INCOMPLETE_CONTRACT_METADATA"}
        if spec.get("state") != "open" or spec.get("is_active") is not True:
            return {"status": "REJECTED_INSTRUMENT_NOT_OPEN"}
        if spec.get("kind") != "future":
            return {"status": "PENDING_UNSUPPORTED_INSTRUMENT_KIND"}
        instrument_type = str(spec.get("instrument_type", "")).lower()
        if instrument_type not in {"reversed", "linear"}:
            return {"status": "PENDING_UNSUPPORTED_CONTRACT_TYPE"}
        try:
            contract_size = Decimal(str(spec["contract_size"]))
            min_amount = Decimal(str(spec["min_trade_amount"]))
            tick_size = Decimal(str(spec["tick_size"]))
        except (InvalidOperation, TypeError, ValueError):
            return {"status": "REJECTED_INVALID_CONTRACT_SIZING_FIELDS"}
        if any(not x.is_finite() or x <= 0 for x in (contract_size, min_amount, tick_size)):
            return {"status": "REJECTED_INVALID_CONTRACT_SIZING_FIELDS"}
        return {
            "status": "CONTRACT_METADATA_VALIDATED_NOT_ORDER_READY",
            "instrument_name": spec["instrument_name"],
            "kind": spec["kind"],
            "instrument_type": instrument_type,
            "amount_unit": "USD" if instrument_type == "reversed" else "base_currency",
            "contract_size": str(contract_size),
            "min_trade_amount": str(min_amount),
            "tick_size": str(tick_size),
            "state": spec["state"],
            "is_active": spec["is_active"],
            "order_submission_enabled": False,
            "requires_amount_increment_and_margin_validation": True,
        }
