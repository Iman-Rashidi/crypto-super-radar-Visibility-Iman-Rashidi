"""Isolated Bybit Demo executor. Live endpoints are rejected unconditionally."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import time
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from urllib.parse import urlencode

import requests

DEMO_BASE_URL = "https://api-demo.bybit.com"
MAX_POSITION_USDT = Decimal("50")
COPY_MULTIPLIER = Decimal("0.25")
STOP_LOSS_PCT = Decimal("0.15")
TAKE_PROFIT_PCT = Decimal("0.45")
RECV_WINDOW = "5000"


class BybitDemoExecutor:
    def __init__(
        self, *, session=None, base_url=DEMO_BASE_URL, db_path=None,
        api_key=None, api_secret=None, symbol_map=None
    ):
        if base_url != DEMO_BASE_URL:
            raise ValueError("FAIL_CLOSED: only https://api-demo.bybit.com is permitted")
        self.base_url = DEMO_BASE_URL
        self.session = session or requests.Session()
        self.api_key = api_key if api_key is not None else os.getenv("BYBIT_DEMO_API_KEY", "")
        self.api_secret = api_secret if api_secret is not None else os.getenv("BYBIT_DEMO_API_SECRET", "")
        if symbol_map is not None:
            self.symbol_map = symbol_map
        else:
            # Unset GitHub Actions vars arrive as empty strings, not missing
            # env vars; blank must mean "no symbol map", not a JSON crash
            # that kills the scheduled demo cycle before it can report.
            raw_symbol_map = os.getenv("BYBIT_DEMO_SYMBOL_MAP_JSON", "").strip()
            self.symbol_map = json.loads(raw_symbol_map) if raw_symbol_map else {}
        if db_path is None:
            root = Path(os.getenv("INDEPENDENT_RADAR_DATA_DIR", "./independent_radar_data"))
            root.mkdir(parents=True, exist_ok=True)
            db_path = os.getenv("INDEPENDENT_RADAR_MIRROR_DB_PATH", str(root / "smart_wallet_mirror.sqlite3"))
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS bybit_demo_orders(
                    idempotency_key TEXT PRIMARY KEY, tx_hash TEXT NOT NULL,
                    wallet TEXT NOT NULL, symbol TEXT NOT NULL, status TEXT NOT NULL,
                    order_id TEXT, created_at TEXT NOT NULL, response_json TEXT
                )"""
            )

    @staticmethod
    def _key(fill):
        raw = "|".join(
            str(fill.get(key, ""))
            for key in ("chain", "tx_hash", "token_address", "side", "quantity", "execution_price")
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    def _claim(self, key, fill, symbol):
        with sqlite3.connect(self.db_path) as connection:
            cursor = connection.execute(
                """INSERT OR IGNORE INTO bybit_demo_orders
                (idempotency_key,tx_hash,wallet,symbol,status,created_at)
                VALUES(?,?,?,?,?,?)""",
                (key, fill["tx_hash"], fill["wallet"], symbol, "SUBMITTING", str(int(time.time()))),
            )
            return cursor.rowcount == 1

    def _set_status(self, key, status, order_id=None, response=None):
        with sqlite3.connect(self.db_path) as connection:
            connection.execute(
                "UPDATE bybit_demo_orders SET status=?,order_id=?,response_json=? WHERE idempotency_key=?",
                (status, order_id, json.dumps(response or {}, separators=(",", ":"))[:4000], key),
            )

    def _request(self, method, path, params=None):
        if not self.api_key or not self.api_secret:
            raise RuntimeError("BYBIT_DEMO_CREDENTIALS_MISSING")
        timestamp = str(int(time.time() * 1000))
        params = params or {}
        payload = (
            urlencode(sorted((key, str(value)) for key, value in params.items()))
            if method == "GET"
            else json.dumps(params, separators=(",", ":"))
        )
        signature = hmac.new(
            self.api_secret.encode(),
            (timestamp + self.api_key + RECV_WINDOW + payload).encode(),
            "sha256",
        ).hexdigest()
        headers = {
            "X-BAPI-API-KEY": self.api_key,
            "X-BAPI-TIMESTAMP": timestamp,
            "X-BAPI-RECV-WINDOW": RECV_WINDOW,
            "X-BAPI-SIGN": signature,
            "Content-Type": "application/json",
        }
        url = self.base_url + path
        response = (
            self.session.get(url, params=params, headers=headers, timeout=15)
            if method == "GET"
            else self.session.post(url, json=params, headers=headers, timeout=15)
        )
        response.raise_for_status()
        body = response.json()
        if body.get("retCode") != 0:
            raise RuntimeError("BYBIT_API_REJECTED_" + str(body.get("retCode", "UNKNOWN")))
        return body.get("result") or {}

    @staticmethod
    def _floor_step(value, step):
        return (value / step).to_integral_value(rounding=ROUND_DOWN) * step

    @staticmethod
    def _open_positions(result, symbol):
        positions = []
        for item in result.get("list") or []:
            if item.get("symbol") != symbol:
                continue
            try:
                size = Decimal(str(item.get("size", "0")))
            except Exception:
                continue
            if size > 0:
                positions.append((str(item.get("side") or ""), size))
        return positions

    def _verify_order_fill(self, symbol, order_id):
        realtime = self._request(
            "GET", "/v5/order/realtime",
            {"category": "linear", "symbol": symbol, "orderId": order_id},
        )
        orders = realtime.get("list") or []
        if not orders:
            return {"status": "ORDER_STATUS_UNKNOWN_NO_RETRY"}
        order = orders[0]
        order_status = str(order.get("orderStatus") or "")
        if order_status not in {"Filled", "PartiallyFilled"}:
            if order_status in {"New", "Created", "Untriggered"}:
                return {
                    "status": "ORDER_ACCEPTED_PENDING_FILL",
                    "order_status": order_status,
                    "executed_qty": str(order.get("cumExecQty") or "0"),
                }
            return {"status": "ORDER_NOT_FILLED", "order_status": order_status}

        executions = self._request(
            "GET", "/v5/execution/list",
            {"category": "linear", "symbol": symbol, "orderId": order_id},
        )
        fills = executions.get("list") or []
        matching = [item for item in fills if str(item.get("orderId") or "") == str(order_id)]
        if not matching:
            return {"status": "FILL_EVIDENCE_MISSING_NO_RETRY", "order_status": order_status}
        executed_qty = sum((Decimal(str(item.get("execQty") or "0")) for item in matching), Decimal("0"))
        if executed_qty <= 0:
            return {"status": "FILL_EVIDENCE_ZERO_NO_RETRY", "order_status": order_status}
        return {
            "status": "FILLED_DEMO" if order_status == "Filled" else "PARTIALLY_FILLED_DEMO",
            "order_status": order_status,
            "executed_qty": str(executed_qty),
            "average_price": str(order.get("avgPrice") or ""),
        }

    def execute_verified_fill(self, fill):
        if str(fill.get("status", "")).upper() != "VERIFIED":
            return {"status": "PENDING_UNVERIFIED_RECEIPT"}
        required = ("chain", "tx_hash", "wallet", "token_address", "side", "quantity", "execution_price")
        if any(not fill.get(key) for key in required):
            return {"status": "PENDING_INCOMPLETE_VERIFIED_FILL"}
        if fill.get("wallet_status") not in (None, "ACTIVE"):
            return {"status": "SKIPPED_TRADER_FIRED"}
        map_key = str(fill["chain"]).lower() + ":" + str(fill["token_address"]).lower()
        symbol = str(self.symbol_map.get(map_key, "")).upper().strip()
        if not symbol:
            return {"status": "SKIPPED_NOT_LISTED", "reason": "NO_EXPLICIT_TOKEN_TO_BYBIT_SYMBOL_MAPPING"}
        if not self.api_key or not self.api_secret:
            return {"status": "SKIPPED_CREDENTIALS_MISSING"}
        side = str(fill["side"]).lower()
        if side not in ("buy", "sell"):
            return {"status": "REJECTED_INVALID_SIDE"}
        key = self._key(fill)
        if not self._claim(key, fill, symbol):
            return {"status": "DUPLICATE_IGNORED", "idempotency_key": key}

        try:
            instrument = self._request(
                "GET", "/v5/market/instruments-info", {"category": "linear", "symbol": symbol}
            )
            items = instrument.get("list") or []
            if not items or items[0].get("symbol") != symbol or items[0].get("status") != "Trading":
                self._set_status(key, "SKIPPED_NOT_LISTED")
                return {"status": "SKIPPED_NOT_LISTED", "symbol": symbol}

            wallet = self._request("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"})
            accounts = wallet.get("list") or []
            available = Decimal(str(accounts[0].get("totalAvailableBalance", "0"))) if accounts else Decimal("0")
            source_notional = Decimal(str(fill["quantity"])) * Decimal(str(fill["execution_price"]))
            allocation = min(MAX_POSITION_USDT, source_notional * COPY_MULTIPLIER)
            if available < allocation:
                self._set_status(key, "SKIPPED_INSUFFICIENT_BALANCE")
                return {"status": "SKIPPED_INSUFFICIENT_BALANCE"}

            # Never let a source-token SELL create a new Bybit short.
            # A SELL is accepted only as a reduce-only close against an existing long.
            position_result = self._request(
                "GET", "/v5/position/list", {"category": "linear", "symbol": symbol}
            )
            open_positions = self._open_positions(position_result, symbol)
            if side == "buy" and open_positions:
                self._set_status(key, "SKIPPED_EXISTING_POSITION")
                return {"status": "SKIPPED_EXISTING_POSITION", "symbol": symbol}
            if side == "sell":
                long_size = sum((size for position_side, size in open_positions if position_side == "Buy"), Decimal("0"))
                short_size = sum((size for position_side, size in open_positions if position_side == "Sell"), Decimal("0"))
                if short_size > 0 or long_size <= 0:
                    self._set_status(key, "SKIPPED_NO_LONG_TO_REDUCE")
                    return {"status": "SKIPPED_NO_LONG_TO_REDUCE", "symbol": symbol}

            lot = items[0].get("lotSizeFilter") or {}
            price_filter = items[0].get("priceFilter") or {}
            step = Decimal(str(lot.get("qtyStep", "0.001")))
            min_qty = Decimal(str(lot.get("minOrderQty", "0")))
            quantity = self._floor_step(
                allocation / Decimal(str(fill["execution_price"])), step
            )
            if side == "sell":
                quantity = min(quantity, long_size)
            if quantity < min_qty or quantity <= 0:
                self._set_status(key, "SKIPPED_BELOW_MINIMUM")
                return {"status": "SKIPPED_BELOW_MINIMUM"}

            tick = Decimal(str(price_filter.get("tickSize", "0.01")))
            reference_price = Decimal(str(fill["execution_price"]))
            is_buy = side == "buy"
            stop_loss = self._floor_step(
                reference_price * (Decimal("1") - STOP_LOSS_PCT if is_buy else Decimal("1") + STOP_LOSS_PCT),
                tick,
            )
            take_profit = self._floor_step(
                reference_price * (Decimal("1") + TAKE_PROFIT_PCT if is_buy else Decimal("1") - TAKE_PROFIT_PCT),
                tick,
            )
            order = {
                "category": "linear",
                "symbol": symbol,
                "side": "Buy" if is_buy else "Sell",
                "orderType": "Market",
                "qty": str(quantity),
                "timeInForce": "IOC",
                "positionIdx": 0,
                "orderLinkId": key,
            }
            if is_buy:
                order.update({
                    "tpslMode": "Full",
                    "takeProfit": str(take_profit),
                    "stopLoss": str(stop_loss),
                    "tpTriggerBy": "MarkPrice",
                    "slTriggerBy": "MarkPrice",
                    "tpOrderType": "Market",
                    "slOrderType": "Market",
                })
            else:
                order["reduceOnly"] = True

            result = self._request("POST", "/v5/order/create", order)
            order_id = result.get("orderId")
            if not order_id:
                self._set_status(key, "ORDER_ID_MISSING_NO_RETRY", response=result)
                return {"status": "ORDER_ID_MISSING_NO_RETRY", "idempotency_key": key}
            self._set_status(key, "SUBMITTED_DEMO", order_id, result)

            try:
                fill_result = self._verify_order_fill(symbol, order_id)
            except (requests.RequestException, RuntimeError, ValueError, TypeError):
                self._set_status(key, "SUBMITTED_STATUS_UNKNOWN_NO_RETRY", order_id, result)
                return {
                    "status": "SUBMITTED_STATUS_UNKNOWN_NO_RETRY",
                    "order_id": order_id,
                    "idempotency_key": key,
                }

            self._set_status(key, fill_result["status"], order_id, fill_result)
            return {
                **fill_result,
                "symbol": symbol,
                "qty": str(quantity),
                "allocation_usdt": str(allocation),
                "order_id": order_id,
                "idempotency_key": key,
                "reduce_only": not is_buy,
            }
        except requests.RequestException:
            self._set_status(key, "UNKNOWN_NO_RETRY")
            return {"status": "UNKNOWN_NO_RETRY", "idempotency_key": key}
        except RuntimeError as exc:
            self._set_status(key, "FAILED_NO_RETRY", response={"error": str(exc)})
            return {"status": "FAILED_NO_RETRY", "reason": str(exc)}
