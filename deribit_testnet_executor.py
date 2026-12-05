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
                 max_order_usd="50", copy_multiplier="0.25", rpc_timeout=15):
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
        self._dynamic_instruments = set()
        self._instrument_cache = {}
        self._market_catalog_cache = {}
        self.rpc_timeout = max(1, int(rpc_timeout))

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
        try:
            try:
                raw_response = ws.recv(timeout=self.rpc_timeout)
            except TypeError as compatibility_error:
                # Lightweight injected test doubles may expose recv() without
                # the websockets timeout keyword. Production websockets supports it.
                if "timeout" not in str(compatibility_error):
                    raise
                raw_response = ws.recv()
            response = json.loads(raw_response)
        except TimeoutError as exc:
            # Never replay an RPC that may have reached Deribit. A timed-out
            # order submission is ambiguous and must be reconciled via SAFE_HOLD.
            try:
                ws.close()
            finally:
                self._ws = None
                self._access_token = ""
                self._token_expires_at = 0.0
            raise RuntimeError("DERIBIT_RPC_TIMEOUT_AMBIGUOUS") from exc
        if response.get("id") != self._rpc_id:
            raise RuntimeError("DERIBIT_RESPONSE_ID_MISMATCH")
        if response.get("error"):
            error = response["error"]
            code = error.get("code", "UNKNOWN") if isinstance(error, dict) else "UNKNOWN"
            # Deribit error messages identify invalid parameters (e.g. amount,
            # instrument or margin validation). Keep the message bounded and
            # avoid logging request parameters or authentication material.
            message = error.get("message", "") if isinstance(error, dict) else ""
            message = " ".join(str(message).split())[:160]
            suffix = f":{message}" if message else ""
            raise RuntimeError(f"DERIBIT_API_REJECTED_{code}{suffix}")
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
        if currency not in {"BTC", "ETH", "USDC", "USDT", "USD"}:
            raise ValueError("unsupported account currency")
        return self._rpc("private/get_account_summary", {"currency": currency}, authenticated=True)

    def account_summaries(self):
        result = self._rpc("private/get_account_summaries", {}, authenticated=True)
        if not isinstance(result, dict) or not isinstance(result.get("summaries"), list):
            raise RuntimeError("DERIBIT_ACCOUNT_SUMMARIES_INVALID")
        return result["summaries"]

    def get_positions(self, currency="BTC", kind="future"):
        if currency not in {"BTC", "ETH", "USDC", "USDT"} or kind not in {"future", "option", "spot"}:
            raise ValueError("unsupported position query")
        result = self._rpc("private/get_positions", {"currency": currency, "kind": kind}, authenticated=True)
        if not isinstance(result, list):
            raise RuntimeError("DERIBIT_POSITIONS_RESPONSE_INVALID")
        return result

    def get_open_orders(self, currency="BTC", kind="future"):
        if currency not in {"BTC", "ETH", "USDC", "USDT"} or kind not in {"future", "option", "spot"}:
            raise ValueError("unsupported open-order query")
        result = self._rpc("private/get_open_orders_by_currency",
                           {"currency": currency, "kind": kind}, authenticated=True)
        if not isinstance(result, list):
            raise RuntimeError("DERIBIT_OPEN_ORDERS_RESPONSE_INVALID")
        return result

    def _currency_usd_rate(self, currency):
        """Read the live Deribit Testnet index conversion for supported currencies."""
        currency = str(currency or "").upper()
        if currency == "USD":
            return Decimal("1")
        if currency in {"BTC", "ETH", "USDC", "USDT"}:
            result = self._rpc(
                "public/get_index_price",
                {"index_name": f"{currency.lower()}_usd"},
            )
            if not isinstance(result, dict):
                raise RuntimeError("DERIBIT_COLLATERAL_FX_UNAVAILABLE")
            price = self._decimal(result.get("index_price"), "collateral_index_price")
            if price <= 0:
                raise RuntimeError("DERIBIT_COLLATERAL_FX_UNAVAILABLE")
            return price
        raise RuntimeError(f"DERIBIT_COLLATERAL_CURRENCY_UNSUPPORTED:{currency or 'UNKNOWN'}")

    def resolve_instrument(self, symbol):
        """Discover an active linear/inverse future for a source coin, never an option."""
        key = str(symbol or "").upper().strip()
        if not key:
            raise ValueError("instrument symbol is required")
        configured = self.instrument_map.get(key)
        if configured:
            return str(configured)
        if key in self._instrument_cache:
            return self._instrument_cache[key]
        candidates = []
        for settlement in ("BTC", "ETH", "USDC", "USDT"):
            if settlement not in self._market_catalog_cache:
                rows = self.instruments(settlement, "future")
                if not isinstance(rows, list):
                    raise RuntimeError("DERIBIT_INSTRUMENT_DISCOVERY_INVALID")
                self._market_catalog_cache[settlement] = rows
            for row in self._market_catalog_cache[settlement]:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("instrument_name") or "")
                base = str(row.get("base_currency") or "").upper()
                kind = str(row.get("instrument_type") or "").lower()
                settle = str(row.get("settlement_currency") or settlement).upper()
                if (base == key and name and row.get("state") == "open"
                        and row.get("is_active") is True
                        and kind in {"reversed", "linear"}
                        and settle in {"BTC", "ETH", "USDC", "USDT"}):
                    candidates.append(row)
        if not candidates:
            self._instrument_cache[key] = None
            raise ValueError(f"DERIBIT_NO_ACTIVE_SUPPORTED_FUTURE:{key}")
        candidates.sort(key=lambda row: (
            0 if str(row.get("instrument_name", "")).endswith("-PERPETUAL") else 1,
            0 if str(row.get("settlement_currency", "")).upper() in {"USDC", "USDT"} else 1,
            str(row.get("instrument_name", "")),
        ))
        selected = candidates[0]
        instrument = str(selected["instrument_name"])
        self.instrument_map[key] = instrument
        self._instrument_cache[key] = instrument
        self._dynamic_instruments.add(instrument)
        self._instrument_cache[instrument] = instrument
        return instrument

    def normalize_order_amount(self, instrument_name, amount):
        """Validate native order quantity without treating contract_size as a lot step."""
        self._require_allowlisted_instrument(instrument_name)
        details = self.instrument_details(instrument_name)
        kind = str(details.get("instrument_type") or details.get("future_type") or "").lower()
        contract_size = self._decimal(details.get("contract_size"), "contract_size")
        minimum = self._decimal(details.get("min_trade_amount"), "min_trade_amount")
        qty = self._decimal(amount, "amount")
        if kind not in {"reversed", "linear"} or contract_size <= 0 or minimum <= 0:
            raise RuntimeError("DERIBIT_CONTRACT_METADATA_UNSUPPORTED")
        if qty < 0:
            raise ValueError("amount must not be negative")
        if qty == 0:
            return Decimal("0")
        if qty < minimum:
            raise RuntimeError(
                f"BELOW_MIN_TRADE_AMOUNT:requested={qty}:minimum={minimum}"
            )

        # Deribit Support (API guidance, updated 2026-09-15) defines
        # min_trade_amount as the smallest accepted order quantity and states
        # fractional contracts are allowed when it is below contract_size.
        # lot_size is reserved for fee-lot counting and is not an order step.
        # Therefore preserve the requested Decimal quantity: do not round up,
        # infer a step from contract_size/lot_size, or require an undocumented
        # amount_step field.
        return qty

    def effective_leverage_snapshot(self, instrument_name, amount):
        """Calculate account-wide leverage in USD; missing margin or position data blocks entry."""
        self._require_allowlisted_instrument(instrument_name)
        # USD can be returned as a collateral summary currency on unified /
        # cross-collateral accounts. It is valid USD-denominated collateral,
        # but is not a currency argument for the per-currency positions API.
        currencies = ("BTC", "ETH", "USDC", "USDT")
        summaries = self.account_summaries()
        if not summaries:
            raise RuntimeError("DERIBIT_MARGIN_SUMMARY_UNAVAILABLE")
        # Resolve the instrument's actual settlement currency before reading
        # collateral. In non-cross-collateral accounts, unrelated wallet rows
        # are not margin for this contract and must not block its entry.
        instrument_spec = self._rpc("public/get_instrument", {"instrument_name": instrument_name})
        if not isinstance(instrument_spec, dict):
            raise RuntimeError("DERIBIT_ORDER_INSTRUMENT_UNAVAILABLE")
        settlement_currency = str(instrument_spec.get("settlement_currency") or "").upper()
        if not settlement_currency:
            raise RuntimeError("DERIBIT_ORDER_SETTLEMENT_CURRENCY_MISSING")

        equity_usd = Decimal("0")
        margin_balance_usd = Decimal("0")
        available_usd = Decimal("0")
        cross_collateral = any(row.get("cross_collateral_enabled") is True for row in summaries)
        if cross_collateral:
            summary = next((row for row in summaries
                            if row.get("total_margin_balance_usd") is not None
                            and row.get("total_initial_margin_usd") is not None
                            and row.get("total_equity_usd") is not None), None)
            if not summary:
                raise RuntimeError("DERIBIT_CROSS_MARGIN_TOTALS_UNAVAILABLE")
            margin_balance_usd = self._decimal(summary["total_margin_balance_usd"], "total_margin_balance_usd")
            initial_margin_usd = self._decimal(summary["total_initial_margin_usd"], "total_initial_margin_usd")
            equity_usd = self._decimal(summary["total_equity_usd"], "total_equity_usd")
            available_usd = margin_balance_usd - initial_margin_usd
        else:
            target_summary = next(
                (row for row in summaries
                 if isinstance(row, dict)
                 and str(row.get("currency") or "").upper() == settlement_currency),
                None,
            )
            if target_summary is None:
                raise RuntimeError(f"DERIBIT_SETTLEMENT_MARGIN_SUMMARY_MISSING:{settlement_currency}")
            margin_fields = ("equity", "margin_balance", "available_funds", "initial_margin")
            if any(target_summary.get(key) is None for key in margin_fields):
                raise RuntimeError("DERIBIT_MARGIN_FIELDS_MISSING")
            rate = self._currency_usd_rate(settlement_currency)
            equity_usd = self._decimal(target_summary["equity"], "account_equity") * rate
            margin_balance_usd = self._decimal(target_summary["margin_balance"], "margin_balance") * rate
            available_usd = self._decimal(target_summary["available_funds"], "available_funds") * rate
        if equity_usd <= 0 or margin_balance_usd <= 0 or available_usd < 0:
            raise RuntimeError("DERIBIT_ACCOUNT_MARGIN_UNAVAILABLE")

        open_notional_usd = Decimal("0")
        for currency in currencies:
            # Options are not safely comparable with linear/inverse futures notional here.
            # Any open option exposure therefore blocks new entries until explicitly handled.
            for option_position in self.get_positions(currency, "option"):
                if isinstance(option_position, dict) and abs(self._decimal(option_position.get("size"), "option_position_size")) > 0:
                    raise RuntimeError("DERIBIT_UNSUPPORTED_OPTION_EXPOSURE")
            for position in self.get_positions(currency, "future"):
                if not isinstance(position, dict):
                    raise RuntimeError("DERIBIT_POSITION_DATA_INVALID")
                size = abs(self._decimal(position.get("size"), "position_size"))
                if size == 0:
                    continue
                name = str(position.get("instrument_name") or "")
                spec = self._rpc("public/get_instrument", {"instrument_name": name})
                if not isinstance(spec, dict):
                    raise RuntimeError("DERIBIT_POSITION_INSTRUMENT_UNAVAILABLE")
                mark = self._decimal(position.get("mark_price") or spec.get("settlement_price"), "position_mark_price")
                if mark <= 0:
                    raise RuntimeError("DERIBIT_POSITION_MARK_UNAVAILABLE")
                contract_type = str(spec.get("instrument_type") or "").lower()
                if contract_type == "reversed":
                    # Inverse futures position size is already denominated in USD contracts.
                    notional_usd = size
                elif contract_type == "linear":
                    settlement = str(position.get("settlement_currency") or spec.get("settlement_currency") or currency)
                    notional_usd = size * mark * self._currency_usd_rate(settlement)
                else:
                    raise RuntimeError("DERIBIT_POSITION_CONTRACT_TYPE_UNSUPPORTED")
                open_notional_usd += notional_usd

        spec = instrument_spec
        quote = self._rpc("public/ticker", {"instrument_name": instrument_name})
        if not isinstance(quote, dict):
            raise RuntimeError("DERIBIT_ORDER_MARK_UNAVAILABLE")
        order_mark = self._decimal(quote.get("mark_price") or quote.get("last_price"), "order_mark_price")
        order_amount = self._decimal(amount, "amount")
        if order_mark <= 0 or order_amount <= 0:
            raise RuntimeError("DERIBIT_ORDER_MARK_UNAVAILABLE")
        contract_type = str(spec.get("instrument_type") or "").lower()
        if contract_type == "reversed":
            order_notional_usd = order_amount
        elif contract_type == "linear":
            settlement = str(spec.get("settlement_currency") or "").upper()
            if not settlement:
                raise RuntimeError("DERIBIT_ORDER_SETTLEMENT_CURRENCY_MISSING")
            order_notional_usd = order_amount * order_mark * self._currency_usd_rate(settlement)
        else:
            raise RuntimeError("DERIBIT_ORDER_CONTRACT_TYPE_UNSUPPORTED")
        effective = (open_notional_usd + order_notional_usd) / margin_balance_usd
        return {"equity_usd": equity_usd, "margin_balance_usd": margin_balance_usd,
                "available_funds_usd": available_usd,
                "open_notional_usd": open_notional_usd,
                "proposed_order_notional_usd": order_notional_usd,
                "effective_leverage": effective}

    def _enforce_effective_leverage_cap(self, instrument_name, amount):
        snapshot = self.effective_leverage_snapshot(instrument_name, amount)
        if snapshot["proposed_order_notional_usd"] > self.max_order_usd:
            raise RuntimeError("DERIBIT_ORDER_USD_CAP_EXCEEDED")
        if snapshot["effective_leverage"] > Decimal("3"):
            raise RuntimeError("DERIBIT_EFFECTIVE_LEVERAGE_LIMIT_EXCEEDED")
        required_margin = snapshot["proposed_order_notional_usd"] / Decimal("3")
        if snapshot["available_funds_usd"] < required_margin:
            raise RuntimeError("DERIBIT_AVAILABLE_MARGIN_INSUFFICIENT")
        return snapshot

    def instruments(self, currency="BTC", kind="future"):
        if currency not in {"BTC", "ETH", "USDC", "USDT"} or kind not in {"future", "option", "spot"}:
            raise ValueError("unsupported instrument query")
        return self._rpc("public/get_instruments", {
            "currency": currency, "kind": kind, "expired": False,
        })

    def _require_allowlisted_instrument(self, instrument_name):
        if (not instrument_name
                or (instrument_name not in set(self.instrument_map.values())
                    and instrument_name not in self._dynamic_instruments)):
            raise ValueError("instrument is not explicitly mapped or dynamically discovered")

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
        """Convert a USD notional cap into Deribit's native order-amount unit."""
        notional = self._decimal(notional_usd, "notional_usd")
        if notional <= 0:
            raise ValueError("positive notional is required")
        if notional > self.max_order_usd:
            raise RuntimeError("DERIBIT_ORDER_USD_CAP_EXCEEDED")
        key = str(symbol or "").upper()
        instrument = self.resolve_instrument(key)
        self._require_allowlisted_instrument(instrument)
        details = self.instrument_details(instrument)
        if details.get("state") != "open" or details.get("is_active") is not True:
            raise RuntimeError("DERIBIT_INSTRUMENT_NOT_TRADABLE")

        instrument_type = str(details.get("instrument_type") or details.get("future_type") or "").lower()
        is_inverse = instrument_type == "reversed"
        if instrument_type not in {"reversed", "linear"}:
            raise RuntimeError("DERIBIT_CONTRACT_METADATA_UNSUPPORTED")
        contract_size = self._decimal(details.get("contract_size"), "contract_size")
        minimum = self._decimal(details.get("min_trade_amount"), "min_trade_amount")
        base_currency = str(details.get("base_currency") or "").upper()
        quote_currency = str(details.get("quote_currency") or "").upper()
        settlement_currency = str(details.get("settlement_currency") or "").upper()
        if (contract_size <= 0 or minimum <= 0 or not base_currency
                or not quote_currency or not settlement_currency):
            raise RuntimeError("DERIBIT_CONTRACT_METADATA_UNSUPPORTED")
        if settlement_currency not in {"BTC", "ETH", "USDC", "USDT"}:
            raise RuntimeError("DERIBIT_ORDER_SETTLEMENT_CURRENCY_UNSUPPORTED")
        if is_inverse and (
                quote_currency != "USD" or settlement_currency != base_currency):
            raise RuntimeError("DERIBIT_INVERSE_CURRENCY_METADATA_UNSUPPORTED")

        quote = self.ticker(instrument)
        price = self._decimal(quote.get("mark_price") or quote.get("last_price"), "mark_price")
        if price <= 0:
            raise RuntimeError("DERIBIT_ORDER_MARK_UNAVAILABLE")
        quote_usd_rate = self._currency_usd_rate(quote_currency)

        # Inverse order amounts are already USD-denominated: pass ORDER_USD
        # directly to Deribit. Never divide by contract_size or convert to BTC.
        # Linear amounts are denominated in base_currency and must be converted
        # from quote notional using the instrument's actual quote currency.
        amount = notional if is_inverse else notional / (price * quote_usd_rate)
        # Minimum-size disposition belongs to normalize_order_amount so the
        # basket can journal SKIPPED_BELOW_MIN before any exchange call.
        actual_usd = amount if is_inverse else amount * price * quote_usd_rate
        if actual_usd > notional or actual_usd > self.max_order_usd:
            raise RuntimeError("DERIBIT_ORDER_USD_CAP_EXCEEDED")
        # contract_size is metadata for the value/multiplier of one contract;
        # it is not an amount increment. Deribit explicitly allows fractional
        # contracts when min_trade_amount is below contract_size.
        return amount

    def order_notional_usd(self, instrument_name, amount):
        """Validate one order's USD notional independently of the margin check."""
        self._require_allowlisted_instrument(instrument_name)
        spec = self.instrument_details(instrument_name)
        quote = self.ticker(instrument_name)
        if not isinstance(spec, dict) or not isinstance(quote, dict):
            raise RuntimeError("DERIBIT_ORDER_MARK_UNAVAILABLE")
        mark = self._decimal(quote.get("mark_price") or quote.get("last_price"), "order_mark_price")
        qty = self._decimal(amount, "amount")
        if mark <= 0 or qty <= 0:
            raise RuntimeError("DERIBIT_ORDER_MARK_UNAVAILABLE")
        if self.normalize_order_amount(instrument_name, qty) != qty:
            raise RuntimeError("DERIBIT_ORDER_AMOUNT_NORMALIZATION_CHANGED")
        kind = str(spec.get("instrument_type") or "").lower()
        if kind == "reversed":
            notional = qty
        elif kind == "linear":
            settlement = str(spec.get("settlement_currency") or "").upper()
            if not settlement:
                raise RuntimeError("DERIBIT_ORDER_SETTLEMENT_CURRENCY_MISSING")
            notional = qty * mark * self._currency_usd_rate(settlement)
        else:
            raise RuntimeError("DERIBIT_ORDER_CONTRACT_TYPE_UNSUPPORTED")
        if notional > self.max_order_usd:
            raise RuntimeError("DERIBIT_ORDER_USD_CAP_EXCEEDED")
        return notional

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
        if not reduce_only:
            # This snapshot enforces both the per-order USD 50 cap and account-wide 3x.
            self._enforce_effective_leverage_cap(instrument_name, amount)
        else:
            # Reduce-only exits bypass opening margin checks but retain the USD 50 cap.
            self.order_notional_usd(instrument_name, amount)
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
                    "instrument_type", "contract_size", "min_trade_amount", "tick_size",
                    "base_currency", "quote_currency", "settlement_currency")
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
            "is_inverse": instrument_type == "reversed",
            "amount_unit": "USD" if instrument_type == "reversed" else "base_currency",
            "base_currency": str(spec["base_currency"]).upper(),
            "quote_currency": str(spec["quote_currency"]).upper(),
            "settlement_currency": str(spec["settlement_currency"]).upper(),
            "contract_size": str(contract_size),
            "min_trade_amount": str(min_amount),
            "tick_size": str(tick_size),
            "state": spec["state"],
            "is_active": spec["is_active"],
            "order_submission_enabled": False,
            "requires_minimum_amount_and_margin_validation": True,
        }
