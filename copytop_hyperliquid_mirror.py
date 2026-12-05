"""Copy.top Hyperliquid leader mirror to Deribit Testnet.

The public source feed is read-only. When both explicit execution gates are
open, up to five eligible leaders are tracked through virtual allocations and
reconciled into netted Deribit Testnet positions. Exchange positions are not
isolated per leader. Existing source positions are baselined, not chased on
first observation.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import sqlite3
import time
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path

import requests

from deribit_testnet_executor import DeribitTestnetExecutor
from crypto_super_radar.database import connect_database, storage_backend
from independent_radar.deribit_leader_basket import DeribitLeaderBasket
from independent_radar.deribit_journal import (
    ensure_journal_tables, acquire_lock, release_lock,
    worker_activity_snapshot, recover_stale_locks, has_unresolved_execution_intents,
)

COPYTOP_BASE_URL = "https://copy.top/v1"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
HYPERLIQUID_REQUEST_INTERVAL_SECONDS = 0.2
SUPPORTED_SYMBOLS = {"BTC", "ETH", "SOL", "XRP"}  # Legacy display/risk compatibility; execution discovers additional futures.
POLL_SECONDS = 60
MAX_LEADERS = 10
MAX_SOURCE_LEVERAGE = Decimal("25")
MIN_SCORE = Decimal("60")
MIN_PROFIT_FACTOR = Decimal("1.2")
MAX_DRAWDOWN_PCT = Decimal("15")
MAX_FILL_AGE_SECONDS = 24 * 60 * 60
COPY_MULTIPLIER = Decimal("0.25")
MAX_POSITION_USD = Decimal("50")
FIRE_AFTER_LOSSES = 2


def _decimal(value, default="0"):
    try:
        result = Decimal(str(value if value is not None else default))
        return result if result.is_finite() else Decimal(default)
    except Exception:
        return Decimal(default)


def _timestamp(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _now():
    return datetime.now(timezone.utc).isoformat()


class CopyTopHyperliquidMirror:
    """Select a risk-gated Hyperliquid leader and mirror its net positions."""

    def __init__(
        self, db_path, session=None, executor=None, base_url=COPYTOP_BASE_URL,
        execute_enabled=None, copy_multiplier=COPY_MULTIPLIER,
        max_position_usd=MAX_POSITION_USD, max_leaders=MAX_LEADERS,
        now_fn=None, sleeper=None, hyperliquid_url=HYPERLIQUID_INFO_URL,
        api_request_interval=HYPERLIQUID_REQUEST_INTERVAL_SECONDS,
        require_durable_storage=False,
    ):
        self.path = str(db_path)
        self.storage_backend = storage_backend()
        self.require_durable_storage = bool(require_durable_storage)
        if self.storage_backend == "LOCAL_SQLITE": Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.session = session or requests.Session()
        self.base_url = base_url.rstrip("/")
        self.executor = executor or DeribitTestnetExecutor(
            instrument_map={
                "BTC": "BTC-PERPETUAL",
                "ETH": "ETH-PERPETUAL",
                "SOL": "SOL_USDC-PERPETUAL",
                "XRP": "XRP_USDC-PERPETUAL",
            },
            max_order_usd=str(max_position_usd),
            copy_multiplier=str(copy_multiplier),
        )
        copy_requested = (
            str(os.getenv("DERIBIT_TESTNET_COPY_ENABLED", "")).lower() == "true"
            if execute_enabled is None else bool(execute_enabled)
        )
        self.execution_gate_error = ""
        durable_storage_ok = (not self.require_durable_storage or self.storage_backend == "TURSO_CLOUD_SQLITE")
        if copy_requested and not durable_storage_ok:
            self.execution_gate_error = "DURABLE_TURSO_STORAGE_REQUIRED"
        elif copy_requested and not getattr(self.executor, "orders_enabled", False):
            self.execution_gate_error = "DERIBIT_TESTNET_ORDER_GATE_CLOSED"
        self.execute_enabled = bool(copy_requested and durable_storage_ok and getattr(self.executor, "orders_enabled", False))
        self.copy_multiplier = _decimal(copy_multiplier)
        self.max_position_usd = _decimal(max_position_usd)
        self.max_leaders = max(1, min(int(max_leaders), 10))
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.sleeper = sleeper or time.sleep
        self.hyperliquid_url = str(hyperliquid_url).rstrip("/")
        self.api_request_interval = max(0.0, float(api_request_interval))
        self._one_shot_lock_token = ""
        self._last_hyperliquid_request_at = None
        if self.copy_multiplier <= 0 or self.copy_multiplier > 1 or self.max_position_usd <= 0:
            raise ValueError("invalid copy sizing configuration")
        self.init_db()

    @contextmanager
    def db(self):
        conn = connect_database(self.path)
        if hasattr(conn, "row_factory"): conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self):
        with self.db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS hl_mirror_meta(
                key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS hl_mirror_leaders(
                wallet TEXT PRIMARY KEY, label TEXT, status TEXT NOT NULL DEFAULT 'ACTIVE',
                loss_streak INTEGER NOT NULL DEFAULT 0, score REAL, updated_at TEXT NOT NULL,
                profile_json TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS hl_mirror_fills(
                fill_key TEXT PRIMARY KEY, wallet TEXT NOT NULL, coin TEXT NOT NULL,
                closed_pnl REAL NOT NULL, fill_at TEXT NOT NULL, outcome TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS hl_source_positions(
                wallet TEXT NOT NULL, coin TEXT NOT NULL, source_size TEXT NOT NULL,
                source_value_usd TEXT NOT NULL, dex TEXT NOT NULL DEFAULT '',
                mirror_armed INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL, PRIMARY KEY(wallet,coin))""")
            columns = {row[1] for row in c.execute("PRAGMA table_info(hl_source_positions)")}
            if "mirror_armed" not in columns:
                c.execute("ALTER TABLE hl_source_positions ADD COLUMN mirror_armed INTEGER NOT NULL DEFAULT 0")
            c.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_positions(
                wallet TEXT NOT NULL, coin TEXT NOT NULL, instrument_name TEXT NOT NULL,
                side TEXT NOT NULL, target_amount TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY(wallet,coin))""")
            c.execute("""CREATE TABLE IF NOT EXISTS hl_mirror_events(
                event_key TEXT PRIMARY KEY, wallet TEXT NOT NULL, coin TEXT NOT NULL,
                action TEXT NOT NULL, status TEXT NOT NULL, payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_fills(
                trade_id TEXT PRIMARY KEY, wallet TEXT NOT NULL, coin TEXT NOT NULL,
                instrument_name TEXT NOT NULL, order_id TEXT NOT NULL, direction TEXT,
                amount TEXT, price TEXT, realized_pnl TEXT, pnl_currency TEXT,
                fee TEXT, fee_currency TEXT, traded_at TEXT NOT NULL)""")

    def _get(self, path, params=None):
        response = self.session.get(
            f"{self.base_url}/{path.lstrip('/')}",
            params=params or {}, timeout=15,
            headers={"Accept": "application/json", "User-Agent": "IndependentRadar-HyperliquidMirror/1.0"},
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError("COPYTOP_RESPONSE_INVALID")
        return data

    def leaderboard(self):
        data = self._get("hyperliquid/traders", {
            "window": "30d", "sort": "pnl", "limit": self.max_leaders,
        })
        rows = data.get("traders")
        if not isinstance(rows, list):
            raise RuntimeError("COPYTOP_HYPERLIQUID_LEADERBOARD_INVALID")
        return rows

    @staticmethod
    def _http_error_detail(exc):
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
        body = getattr(response, "text", "") or ""
        body = str(body).replace("\\n", " ")[:240]
        return {
            "type": type(exc).__name__,
            "status_code": status,
            "body": body,
            "message": str(exc)[:240],
        }

    def _post_hyperliquid_info(self, payload):
        now = time.monotonic()
        if self._last_hyperliquid_request_at is not None:
            wait = self.api_request_interval - (now - self._last_hyperliquid_request_at)
            if wait > 0:
                self.sleeper(wait)
        self._last_hyperliquid_request_at = time.monotonic()
        response = self.session.post(
            self.hyperliquid_url, json=payload, timeout=15,
            headers={"Content-Type": "application/json", "Accept": "application/json",
                     "User-Agent": "IndependentRadar-HyperliquidMirror/1.0"},
        )
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _normalize_hyperliquid_positions(state):
        positions = []
        for item in state.get("assetPositions") or []:
            if not isinstance(item, dict):
                continue
            pos = item.get("position") if isinstance(item.get("position"), dict) else item
            coin = str(pos.get("coin") or "").upper()
            size = _decimal(pos.get("szi"))
            if not coin or size == 0:
                continue
            value = abs(_decimal(pos.get("positionValue")))
            mark = value / abs(size) if value > 0 else Decimal("0")
            leverage = pos.get("leverage") or {}
            if not isinstance(leverage, dict):
                leverage = {"value": leverage}
            positions.append({
                "coin": coin, "dex": "", "size": str(size),
                "positionValue": str(value), "markPx": str(mark),
                "entryPx": pos.get("entryPx"),
                "leverage": leverage.get("value", 0),
            })
        return positions

    def _derive_official_metrics(self, row, positions, fills):
        supplied = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        score = supplied.get("score", row.get("score"))
        drawdown = supplied.get("maxDd30dPct", row.get("maxDd30dPct"))
        closed = [x for x in fills if isinstance(x, dict) and _decimal(x.get("closedPnl")) != 0]
        wins = sum((_decimal(x.get("closedPnl")) for x in closed if _decimal(x.get("closedPnl")) > 0), Decimal("0"))
        losses = abs(sum((_decimal(x.get("closedPnl")) for x in closed if _decimal(x.get("closedPnl")) < 0), Decimal("0")))
        profit_factor = (wins / losses) if losses > 0 else (Decimal("99") if wins > 0 else Decimal("0"))
        fill_times = [int(x.get("time") or 0) for x in fills if int(x.get("time") or 0) > 0]
        last_fill = (datetime.fromtimestamp(max(fill_times) / 1000, timezone.utc).isoformat()
                     if fill_times else None)
        supplied_leverage = supplied.get("leverageUsual", row.get("leverageUsual"))
        def has_deribit_market(position):
            coin = str(position.get("coin") or "").upper()
            if not coin or position.get("dex") or ":" in coin:
                return False
            resolver = getattr(self.executor, "resolve_instrument", None)
            if callable(resolver):
                try:
                    return bool(resolver(coin))
                except (ValueError, RuntimeError):
                    return False
            return coin in (getattr(self.executor, "instrument_map", {}) or {})
        current_leverage = max((
            _decimal(x.get("leverage")) for x in positions
            if has_deribit_market(x) and _decimal(x.get("size")) != 0
        ), default=Decimal("0"))
        return {
            "score": score if score is not None else 0,
            "profitFactor": str(profit_factor),
            "maxDd30dPct": drawdown if drawdown is not None else 1000,
            "leverageUsual": supplied_leverage if supplied_leverage is not None else str(current_leverage),
            "lastFillAt": last_fill,
            "_derived": {
                "profitFactor": "official_userFills_closedPnl_30d_sample",
                "leverageUsual": "leaderboard_value_or_current_open_position_max",
                "lastFillAt": "official_userFills_latest_timestamp",
            },
        }

    def official_trader_profile(self, wallet, row):
        state = self._post_hyperliquid_info({"type": "clearinghouseState", "user": wallet})
        if not isinstance(state, dict) or not isinstance(state.get("assetPositions"), list):
            raise RuntimeError("HYPERLIQUID_CLEARINGHOUSE_STATE_INVALID")
        raw_fills = self._post_hyperliquid_info({"type": "userFills", "user": wallet})
        if not isinstance(raw_fills, list):
            raise RuntimeError("HYPERLIQUID_USER_FILLS_INVALID")
        positions = self._normalize_hyperliquid_positions(state)
        fills = []
        for item in raw_fills:
            if not isinstance(item, dict):
                continue
            fills.append({
                **item,
                "size": item.get("sz", item.get("size", "0")),
            })
        metrics = self._derive_official_metrics(row, positions, fills)
        return {
            "profile": {
                "displayName": row.get("displayName") or row.get("name") or wallet,
                "isActive": True,
                "metrics": metrics,
            },
            "live": {"degraded": False, "positions": positions, "fills": fills},
            "_source": "HYPERLIQUID_OFFICIAL_INFO",
        }

    def trader_profile(self, wallet):
        return self._get(f"hyperliquid/traders/{wallet}")

    def _record_fills(self, wallet, fills):
        new_losses = 0
        processed = 0
        rows = sorted(
            [x for x in (fills or []) if isinstance(x, dict)],
            key=lambda x: int(x.get("time") or 0),
        )
        with self.db() as c:
            for fill in rows:
                direction = str(fill.get("dir") or "")
                if not direction.lower().startswith("close"):
                    continue
                pnl = _decimal(fill.get("closedPnl"))
                if pnl == 0:
                    continue
                key_data = "|".join(str(fill.get(k, "")) for k in (
                    "time", "coin", "side", "dir", "px", "size", "closedPnl"
                ))
                fill_key = hashlib.sha256((wallet + "|" + key_data).encode()).hexdigest()
                outcome = "LOSS" if pnl < 0 else "WIN"
                cur = c.execute(
                    "INSERT OR IGNORE INTO hl_mirror_fills VALUES(?,?,?,?,?,?)",
                    (fill_key, wallet, str(fill.get("coin") or ""), float(pnl),
                     datetime.fromtimestamp(int(fill.get("time") or 0) / 1000, timezone.utc).isoformat(),
                     outcome),
                )
                if not cur.rowcount:
                    continue
                processed += 1
                row = c.execute(
                    "SELECT loss_streak,status FROM hl_mirror_leaders WHERE wallet=?",
                    (wallet,),
                ).fetchone()
                if not row:
                    continue
                if row["status"] == "FIRED":
                    continue
                streak = int(row["loss_streak"]) + 1 if outcome == "LOSS" else 0
                status = "FIRED" if streak >= FIRE_AFTER_LOSSES else "ACTIVE"
                c.execute(
                    "UPDATE hl_mirror_leaders SET loss_streak=?,status=?,updated_at=? WHERE wallet=?",
                    (streak, status, _now(), wallet),
                )
                if status == "FIRED":
                    new_losses += 1
        return {"processed_close_fills": processed, "fired": bool(new_losses)}

    def _eligibility_reason(self, row, profile_data):
        profile = profile_data.get("profile") or {}
        metrics = profile.get("metrics") or {}
        live = profile_data.get("live") or {}
        if profile.get("isActive") is not True:
            return "REJECTED_INACTIVE_PROFILE"
        if live.get("degraded") is True:
            return "REJECTED_DEGRADED_LIVE_DATA"
        if _decimal(metrics.get("score")) < MIN_SCORE:
            return "REJECTED_SCORE_BELOW_MINIMUM"
        if _decimal(metrics.get("profitFactor")) < MIN_PROFIT_FACTOR:
            return "REJECTED_PROFIT_FACTOR_BELOW_MINIMUM"
        if _decimal(metrics.get("maxDd30dPct")) > MAX_DRAWDOWN_PCT:
            return "REJECTED_DRAWDOWN_ABOVE_LIMIT"
        if _decimal(metrics.get("leverageUsual")) > MAX_SOURCE_LEVERAGE:
            return "REJECTED_USUAL_LEVERAGE_ABOVE_LIMIT"
        last_fill = _timestamp(metrics.get("lastFillAt"))
        if not last_fill:
            return "REJECTED_LAST_FILL_MISSING_OR_INVALID"
        age = (self.now_fn().astimezone(timezone.utc) - last_fill).total_seconds()
        if age < 0 or age > MAX_FILL_AGE_SECONDS:
            return "REJECTED_LAST_FILL_OUTSIDE_24H"
        positions = live.get("positions")
        if not isinstance(positions, list):
            return "REJECTED_POSITIONS_INVALID"
        supported = []
        for pos in positions:
            if not isinstance(pos, dict):
                continue
            coin = str(pos.get("coin") or "").upper()
            dex = str(pos.get("dex") or "")
            if coin not in SUPPORTED_SYMBOLS or dex or _decimal(pos.get("size")) == 0:
                continue
            supported.append(pos)
            if _decimal(pos.get("leverage")) > MAX_SOURCE_LEVERAGE:
                return "REJECTED_SUPPORTED_ASSET_LEVERAGE_ABOVE_LIMIT"
        # A trader may be selected with no currently copyable legs; all
        # non-shared assets are ignored, and only supported assets are mirrored.
        wallet = str(row.get("address") or "").lower()
        if len(wallet) != 42 or not wallet.startswith("0x"):
            return "REJECTED_INVALID_WALLET"
        return "ELIGIBLE"

    def _eligible(self, row, profile_data):
        return self._eligibility_reason(row, profile_data) == "ELIGIBLE"

    def _save_leader_decisions(self, decisions):
        with self.db() as c:
            c.execute(
                """INSERT INTO hl_mirror_meta(key,value) VALUES('last_leader_decisions',?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (json.dumps(decisions, ensure_ascii=False, sort_keys=True),),
            )

    def _leader_state(self, wallet):
        with self.db() as c:
            row = c.execute("SELECT * FROM hl_mirror_leaders WHERE wallet=?", (wallet,)).fetchone()
        return dict(row) if row else None

    def _upsert_leader(self, wallet, profile_data):
        profile = profile_data.get("profile") or {}
        with self.db() as c:
            c.execute("""INSERT INTO hl_mirror_leaders(wallet,label,status,loss_streak,score,updated_at,profile_json)
                VALUES(?,?, 'ACTIVE',0,?,?,?)
                ON CONFLICT(wallet) DO UPDATE SET label=excluded.label,score=excluded.score,
                updated_at=excluded.updated_at,profile_json=excluded.profile_json""",
                (wallet, profile.get("displayName") or wallet,
                 float(_decimal((profile.get("metrics") or {}).get("score"))),
                 _now(), json.dumps(profile_data, sort_keys=True)))
            c.execute("UPDATE hl_mirror_leaders SET status='ACTIVE' WHERE wallet=? AND status!='FIRED'",
                      (wallet,))

    def _active_wallet(self):
        with self.db() as c:
            row = c.execute("SELECT value FROM hl_mirror_meta WHERE key='active_wallet'").fetchone()
        return str(row["value"]) if row else ""

    def _set_active_wallet(self, wallet):
        with self.db() as c:
            c.execute("""INSERT INTO hl_mirror_meta(key,value) VALUES('active_wallet',?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (wallet or "",))

    def _instrument(self, coin):
        resolver = getattr(self.executor, "resolve_instrument", None)
        if callable(resolver):
            try:
                return resolver(coin)
            except (ValueError, RuntimeError):
                return None
        mapping = getattr(self.executor, "instrument_map", {}) or {}
        return mapping.get(coin)

    def _source_position_map(self, live):
        result = {}
        for pos in live.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            coin = str(pos.get("coin") or "").upper()
            dex = str(pos.get("dex") or "")
            size = _decimal(pos.get("size"))
            if dex or ":" in coin or size == 0:
                continue
            resolver = getattr(self.executor, "resolve_instrument", None)
            if callable(resolver):
                try:
                    if not resolver(coin):
                        continue
                except (ValueError, RuntimeError):
                    continue
            elif coin not in (getattr(self.executor, "instrument_map", {}) or {}):
                continue
            mark = _decimal(pos.get("markPx"))
            value = abs(_decimal(pos.get("positionValue"))) or abs(size * mark)
            if value <= 0 or mark <= 0:
                continue
            result[coin] = {
                "coin": coin, "size": size, "value_usd": value,
                "mark_price": mark, "dex": dex,
            }
        return result

    def _mirror_armed_wallet(self):
        with self.db() as c:
            row = c.execute("SELECT value FROM hl_mirror_meta WHERE key='mirror_armed'").fetchone()
        return str(row["value"]) if row else ""

    def _set_mirror_armed_wallet(self, wallet):
        with self.db() as c:
            c.execute("""INSERT INTO hl_mirror_meta(key,value) VALUES('mirror_armed',?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (wallet or "",))

    def _baseline_positions(self, wallet, source_positions):
        """Snapshot every tracked source leg so re-arming never chases stale exposure."""
        stamp = _now()
        with self.db() as c:
            known = {str(r["coin"]) for r in c.execute(
                "SELECT coin FROM hl_source_positions WHERE wallet=?", (wallet,)
            )}
            for coin in sorted(known | set(source_positions)):
                pos = source_positions.get(coin)
                size = str(pos["size"]) if pos else "0"
                value = str(pos["value_usd"]) if pos else "0"
                dex = str(pos["dex"]) if pos else ""
                c.execute("""INSERT INTO hl_source_positions(wallet,coin,source_size,source_value_usd,dex,mirror_armed,updated_at)
                    VALUES(?,?,?,?,?,0,?) ON CONFLICT(wallet,coin) DO UPDATE SET
                    source_size=excluded.source_size,source_value_usd=excluded.source_value_usd,
                    dex=excluded.dex,mirror_armed=0,updated_at=excluded.updated_at""",
                    (wallet, coin, size, value, dex, stamp))
            c.execute("""INSERT INTO hl_mirror_meta(key,value) VALUES(?, '1')
                ON CONFLICT(key) DO UPDATE SET value='1'""", (f"baseline:{wallet}",))

    def _source_delta(self, wallet, coin, current):
        with self.db() as c:
            row = c.execute("SELECT source_size,mirror_armed FROM hl_source_positions WHERE wallet=? AND coin=?",
                            (wallet, coin)).fetchone()
        previous = _decimal(row["source_size"]) if row else Decimal("0")
        current_size = current["size"] if current else Decimal("0")
        armed = bool(row["mirror_armed"]) if row else False
        if current_size != previous:
            armed = True
        with self.db() as c:
            c.execute("""INSERT INTO hl_source_positions(wallet,coin,source_size,source_value_usd,dex,mirror_armed,updated_at)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(wallet,coin) DO UPDATE SET
                source_size=excluded.source_size,source_value_usd=excluded.source_value_usd,
                dex=excluded.dex,mirror_armed=excluded.mirror_armed,updated_at=excluded.updated_at""",
                (wallet, coin, str(current_size), str(current["value_usd"] if current else 0),
                 str(current["dex"] if current else ""), int(armed), _now()))
        return previous, current_size, armed

    def _target_amount(self, coin, source_position):
        if not source_position:
            return Decimal("0")
        allocation = min(source_position["value_usd"] * self.copy_multiplier, self.max_position_usd)
        # Keep the basket in USD notionals until this single conversion point.
        # The executor returns native Deribit units: USD directly for Inverse,
        # base_currency for Linear. Do not divide by contract_size here.
        return self.executor.amount_for_usd(coin, allocation)

    def _wait_order(self, result, requested_amount):
        order = result.get("order") if isinstance(result, dict) else None
        order = order if isinstance(order, dict) else (result if isinstance(result, dict) else {})
        order_id = order.get("order_id")
        if not order_id:
            raise RuntimeError("DERIBIT_ORDER_ID_MISSING")
        state = None
        for _ in range(10):
            state = self.executor.get_order_state(order_id)
            if str(state.get("order_state", "")).lower() in {"filled", "cancelled", "rejected"}:
                break
            self.sleeper(0.5)
        filled = _decimal(state.get("filled_amount")) if isinstance(state, dict) else Decimal("0")
        if filled < requested_amount:
            if str(state.get("order_state", "")).lower() not in {"cancelled", "rejected"}:
                self.executor.cancel_order(order_id)
            return {"status": "PARTIAL_OR_UNFILLED", "filled_amount": str(filled)}
        return {"status": "FILLED", "filled_amount": str(filled), "order_id": order_id}

    def _get_target_size(self, instrument):
        position = self.executor.get_position(instrument)
        return _decimal(position.get("size"))

    def _record_order_fills(self, order_id, wallet, coin, instrument):
        try:
            fills = self.executor.get_user_trades_by_order(order_id)
        except Exception as exc:
            self._record_event(
                hashlib.sha256((str(order_id) + "|PNL_PENDING").encode()).hexdigest(),
                wallet, coin, "PNL", "PNL_UNAVAILABLE",
                {"order_id": str(order_id), "reason": type(exc).__name__},
            )
            return {"status": "PNL_UNAVAILABLE", "reason": type(exc).__name__}
        total = Decimal("0")
        currencies = set()
        with self.db() as c:
            for fill in fills:
                trade_id = str(fill.get("trade_id") or fill.get("id") or "")
                if not trade_id:
                    continue
                pnl = _decimal(fill.get("profit_loss"))
                currency = str(fill.get("profit_loss_currency") or fill.get("fee_currency") or "")
                currencies.add(currency)
                total += pnl
                c.execute("""INSERT OR IGNORE INTO hl_deribit_fills
                    (trade_id,wallet,coin,instrument_name,order_id,direction,amount,price,
                     realized_pnl,pnl_currency,fee,fee_currency,traded_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (trade_id, wallet, coin, instrument, str(order_id),
                     str(fill.get("direction") or ""), str(fill.get("amount") or ""),
                     str(fill.get("price") or ""), str(pnl), currency,
                     str(fill.get("fee") or ""), str(fill.get("fee_currency") or ""),
                     str(fill.get("timestamp") or _now())))
        return {"status": "RECORDED", "trade_count": len(fills),
                "realized_pnl": str(total), "pnl_currencies": sorted(currencies)}

    def _place(self, instrument, side, amount, *, reduce_only=False, label, wallet, coin):
        result = self.executor.submit_order(
            instrument_name=instrument, side=side, amount=amount,
            label=label, reduce_only=reduce_only,
        )
        outcome = self._wait_order(result, amount)
        if outcome.get("status") == "FILLED":
            outcome["pnl"] = self._record_order_fills(outcome["order_id"], wallet, coin, instrument)
        return outcome

    def _close_full(self, wallet, coin, instrument):
        current = self._get_target_size(instrument)
        if current == 0:
            return {"status": "ALREADY_FLAT"}
        side = "sell" if current > 0 else "buy"
        label = "hl-exit-" + hashlib.sha256(f"{wallet}|{coin}|{instrument}|{current}".encode()).hexdigest()[:24]
        outcome = self._place(instrument, side, abs(current), reduce_only=True, label=label,
                              wallet=wallet, coin=coin)
        if outcome.get("status") != "FILLED":
            return outcome
        actual = self._get_target_size(instrument)
        if actual != 0:
            return {"status": "CLOSE_NOT_CONFIRMED", "actual_size": str(actual)}
        return outcome

    def _sync_deribit_position(self, wallet, coin, source_position):
        instrument = self._instrument(coin)
        if not instrument:
            return {"status": "UNMAPPED_INSTRUMENT", "coin": coin}
        desired_amount = self._target_amount(coin, source_position)
        desired_sign = Decimal("0") if not source_position else (
            Decimal("1") if source_position["size"] > 0 else Decimal("-1")
        )
        current_size = self._get_target_size(instrument)
        event_material = f"{wallet}|{coin}|{source_position['size'] if source_position else 0}|{desired_amount}"
        event_key = hashlib.sha256(event_material.encode()).hexdigest()
        if not self.execute_enabled:
            return {"status": "READ_ONLY_CHANGE_DETECTED", "coin": coin,
                    "source_size": str(source_position["size"] if source_position else 0),
                    "desired_amount": str(desired_amount), "order_submitted": False}
        tracked = self._mirror_position(wallet, coin)
        if current_size != 0 and not tracked:
            return {"status": "EXISTING_DERIBIT_POSITION_CONFLICT", "coin": coin}
        current_sign = Decimal("1") if current_size > 0 else (Decimal("-1") if current_size < 0 else Decimal("0"))
        desired_signed = desired_sign * desired_amount
        if current_sign and desired_sign and current_sign != desired_sign:
            close_result = self._close_full(wallet, coin, instrument)
            if close_result.get("status") not in {"FILLED", "ALREADY_FLAT"}:
                return {"status": "CLOSE_NOT_CONFIRMED", "coin": coin, "close_result": close_result}
            current_size = Decimal("0")
            current_sign = Decimal("0")
        if desired_signed == current_size:
            self._save_mirror_position(wallet, coin, instrument, desired_sign, desired_amount)
            return {"status": "ALREADY_SYNCED", "coin": coin}
        delta = abs(desired_signed - current_size)
        if delta <= 0:
            return {"status": "NO_CHANGE", "coin": coin}
        label = "hl-" + event_key[:28]
        if desired_signed == 0 or (current_sign and abs(desired_signed) < abs(current_size)):
            if abs(current_size) <= delta:
                close_result = self._close_full(wallet, coin, instrument)
                if close_result.get("status") not in {"FILLED", "ALREADY_FLAT"}:
                    return {"status": "CLOSE_NOT_CONFIRMED", "coin": coin, "close_result": close_result}
            else:
                close_side = "sell" if current_size > 0 else "buy"
                result = self._place(instrument, close_side, delta, reduce_only=True, label=label,
                                     wallet=wallet, coin=coin)
                if result["status"] != "FILLED":
                    return {"status": result["status"], "coin": coin}
        else:
            open_side = "buy" if desired_signed > 0 else "sell"
            result = self._place(instrument, open_side, delta, label=label, wallet=wallet, coin=coin)
            if result["status"] != "FILLED":
                return {"status": result["status"], "coin": coin}
        actual = self._get_target_size(instrument)
        if actual != desired_signed:
            return {"status": "POSITION_RECONCILIATION_PENDING", "coin": coin,
                    "expected_size": str(desired_signed), "actual_size": str(actual)}
        self._save_mirror_position(wallet, coin, instrument, desired_sign, desired_amount)
        self._record_event(event_key, wallet, coin, "SYNC", "CONFIRMED", {
            "instrument": instrument, "desired_size": str(desired_signed),
            "actual_size": str(actual), "reduce_only_close": desired_signed == 0,
        })
        return {"status": "SYNCED", "coin": coin, "instrument": instrument,
                "target_size": str(actual), "order_submitted": True}

    def _mirror_position(self, wallet, coin):
        with self.db() as c:
            row = c.execute("SELECT * FROM hl_deribit_positions WHERE wallet=? AND coin=?",
                            (wallet, coin)).fetchone()
        return dict(row) if row else None

    def _save_mirror_position(self, wallet, coin, instrument, side, amount):
        with self.db() as c:
            if amount == 0:
                c.execute("DELETE FROM hl_deribit_positions WHERE wallet=? AND coin=?", (wallet, coin))
            else:
                c.execute("""INSERT INTO hl_deribit_positions(wallet,coin,instrument_name,side,target_amount,updated_at)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(wallet,coin) DO UPDATE SET
                    instrument_name=excluded.instrument_name,side=excluded.side,
                    target_amount=excluded.target_amount,updated_at=excluded.updated_at""",
                    (wallet, coin, instrument, "LONG" if side > 0 else "SHORT", str(amount), _now()))

    def _record_event(self, event_key, wallet, coin, action, status, payload):
        with self.db() as c:
            c.execute("INSERT OR IGNORE INTO hl_mirror_events VALUES(?,?,?,?,?,?,?)",
                      (event_key, wallet, coin, action, status,
                       json.dumps(payload, sort_keys=True), _now()))

    def _close_all_mirrored_positions(self):
        with self.db() as c:
            wallets = [str(r["wallet"]) for r in c.execute("SELECT DISTINCT wallet FROM hl_deribit_positions")]
        outcomes = []
        for wallet in wallets:
            outcomes.extend(self._close_wallet_positions(wallet))
        return outcomes

    def _close_wallet_positions(self, wallet):
        if not wallet:
            return []
        with self.db() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM hl_deribit_positions WHERE wallet=?", (wallet,)
            )]
        outcomes = []
        if not self.execute_enabled:
            return [{"coin": r["coin"], "status": "READ_ONLY_CLOSE_REQUIRED"} for r in rows]
        for row in rows:
            current = self._get_target_size(row["instrument_name"])
            if current:
                close_result = self._close_full(wallet, row["coin"], row["instrument_name"])
            else:
                close_result = {"status": "ALREADY_FLAT"}
            flat = self._get_target_size(row["instrument_name"]) == 0
            if flat:
                self._save_mirror_position(wallet, row["coin"], row["instrument_name"], Decimal("0"), Decimal("0"))
                outcomes.append({"coin": row["coin"], "status": "CLOSED",
                                 "pnl": close_result.get("pnl", {"status": "NOT_APPLICABLE"})})
            else:
                outcomes.append({"coin": row["coin"], "status": "CLOSE_NOT_CONFIRMED"})
        return outcomes

    def _profile_positions(self, profile_data):
        live = profile_data.get("live") or {}
        if live.get("degraded") is True:
            raise RuntimeError("COPYTOP_HYPERLIQUID_PROFILE_DEGRADED")
        return self._source_position_map(live)


    def cleanup_synthetic_issue115_leader(self):
        """Remove only the exact Issue-115 synthetic identity, never live exposure or execution evidence."""
        wallet = "0x0000000000000000000000000000000000000115"
        with self.db() as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            def rows(table):
                if table not in tables:
                    return []
                return [dict(row) for row in conn.execute(f"SELECT * FROM {table} WHERE wallet=?", (wallet,)).fetchall()]
            allocations, positions = rows("hl_deribit_leader_allocations"), rows("hl_deribit_positions")
            sources, exchange_fills = rows("hl_source_positions"), rows("hl_deribit_fills")
            meta_decisions = {}
            for key in ("last_leader_decisions", "copy_worker_leader_decisions"):
                meta = conn.execute("SELECT value FROM hl_mirror_meta WHERE key=?", (key,)).fetchone()
                if meta:
                    try:
                        meta_decisions[key] = json.loads(meta["value"])
                    except (TypeError, ValueError):
                        return {"status": "SAFE_HOLD", "reason": "SYNTHETIC_LEADER_DECISION_JSON_INVALID", "meta_key": key}
            if any(_decimal(row.get("target_amount")) != 0 for row in allocations + positions):
                return {"status": "SAFE_HOLD", "reason": "SYNTHETIC_LEADER_HAS_NONZERO_DERIBIT_ALLOCATION"}
            if any(_decimal(row.get("source_size")) != 0 or int(row.get("mirror_armed") or 0) != 0 for row in sources):
                return {"status": "SAFE_HOLD", "reason": "SYNTHETIC_LEADER_HAS_ACTIVE_SOURCE_POSITION"}
            if exchange_fills:
                return {"status": "SAFE_HOLD", "reason": "SYNTHETIC_LEADER_HAS_DERIBIT_FILL_HISTORY"}
            instruments = sorted({str(row.get("instrument_name") or "") for row in allocations + positions if row.get("instrument_name")})
        for instrument in instruments:
            try:
                actual = _decimal(self.executor.get_position(instrument).get("size"))
            except Exception as exc:
                return {"status": "SAFE_HOLD", "reason": "SYNTHETIC_LEADER_EXCHANGE_STATE_UNAVAILABLE",
                        "instrument": instrument, "error_type": type(exc).__name__}
            if actual != 0:
                return {"status": "SAFE_HOLD", "reason": "SYNTHETIC_LEADER_EXCHANGE_POSITION_NOT_FLAT",
                        "instrument": instrument, "actual_size": str(actual)}
        deleted = {}
        with self.db() as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            for table in ("hl_mirror_leaders", "hl_mirror_fills", "hl_source_positions",
                          "hl_deribit_positions", "hl_deribit_leader_allocations", "hl_mirror_events"):
                if table in tables:
                    deleted[table] = int(conn.execute(f"DELETE FROM {table} WHERE wallet=?", (wallet,)).rowcount or 0)
            for key in ("active_wallet", "mirror_armed_wallet"):
                row = conn.execute("SELECT value FROM hl_mirror_meta WHERE key=?", (key,)).fetchone()
                if row and row["value"]:
                    remaining = [item for item in str(row["value"]).split(",") if item.strip().lower() != wallet]
                    value = ",".join(remaining)
                    if value:
                        conn.execute("UPDATE hl_mirror_meta SET value=? WHERE key=?", (value, key))
                    else:
                        conn.execute("DELETE FROM hl_mirror_meta WHERE key=?", (key,))
            for key, decisions in meta_decisions.items():
                if isinstance(decisions, list):
                    decisions = [item for item in decisions if str(item.get("wallet") or "").lower() != wallet]
                    conn.execute("UPDATE hl_mirror_meta SET value=? WHERE key=?",
                                 (json.dumps(decisions, ensure_ascii=False, sort_keys=True), key))
            conn.execute("DELETE FROM hl_mirror_meta WHERE key=?", (f"baseline:{wallet}",))
        return {"status": "CLEANED", "wallet": wallet, "deleted_rows": deleted}

    def _refresh_cycle_lock(self, owner_id):
        """Extend the active cycle lease while this process is alive."""
        stamp = datetime.now(timezone.utc)
        with self.db() as conn:
            cur = conn.execute(
                "UPDATE hl_deribit_lock_leases SET updated_at_utc=?,expires_at_utc=? "
                "WHERE lock_key='stage2_copy_cycle_lock' AND owner_id=?",
                (stamp.isoformat(), (stamp + timedelta(seconds=300)).isoformat(), owner_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError("COPYTOP_CYCLE_LOCK_HEARTBEAT_LOST")

    def _deribit_account_flat_and_no_open_orders(self):
        """Fail closed unless all Testnet futures currencies are flat and order-free."""
        for currency in ("BTC", "ETH", "USDC", "USDT"):
            print("COPYTOP_ACCOUNT_CHECK_START:" + currency, flush=True)
            positions = self.executor.get_positions(currency=currency, kind="future")
            if not isinstance(positions, list):
                raise RuntimeError("DERIBIT_POSITIONS_RESPONSE_INVALID")
            if any(_decimal(item.get("size")) != 0 for item in positions if isinstance(item, dict)):
                return False
            open_orders = self.executor.get_open_orders(currency=currency, kind="future")
            print("COPYTOP_ACCOUNT_CHECK_DONE:" + currency + ":positions=" + str(len(positions)) + ":open_orders=" + str(len(open_orders) if isinstance(open_orders, list) else -1), flush=True)
            if not isinstance(open_orders, list):
                raise RuntimeError("DERIBIT_OPEN_ORDERS_RESPONSE_INVALID")
            if open_orders:
                return False
        return True

    def cycle(self):
        """Run the isolated Stage 2 five-leader virtual allocation basket."""
        with self.db() as conn:
            test_lock = conn.execute("SELECT value FROM hl_mirror_meta WHERE key='stage2_copy_test_lock'").fetchone()
        if test_lock and test_lock["value"] and test_lock["value"] != self._one_shot_lock_token:
            return {"status":"SAFE_HOLD","reason":"COPYTOP_ONE_SHOT_TEST_LOCKED",
                    "orders_submitted":0,"execution_enabled":bool(self.execute_enabled)}
        cycle_token = self._one_shot_lock_token or uuid.uuid4().hex
        with self.db() as conn:
            ensure_journal_tables(conn)
            active_cycle = conn.execute("SELECT value FROM hl_mirror_meta WHERE key='stage2_copy_cycle_lock'").fetchone()
            activity = worker_activity_snapshot(conn, now=self.now_fn().astimezone(timezone.utc),
                                                stale_after_minutes=5) if active_cycle and active_cycle["value"] else None
        lock_recovery = None
        if active_cycle and active_cycle["value"]:
            print("COPYTOP_STALE_LOCK_RECOVERY_START", flush=True)
            try:
                account_flat = self._deribit_account_flat_and_no_open_orders()
                print("COPYTOP_STALE_LOCK_ACCOUNT_VERIFIED:" + str(account_flat), flush=True)
                with self.db() as conn:
                    if has_unresolved_execution_intents(conn):
                        return {"status":"SAFE_HOLD","reason":"UNRESOLVED_DERIBIT_EXECUTION_INTENT",
                                "orders_submitted":0,"execution_enabled":bool(self.execute_enabled)}
                    lock_recovery = recover_stale_locks(
                        conn, account_flat=account_flat,
                        worker_inactive=bool(activity and activity.get("inactive")),
                        allow_legacy=False, now=self.now_fn().astimezone(timezone.utc))
                print("COPYTOP_STALE_LOCK_RECOVERY_RESULT:" + json.dumps(lock_recovery, sort_keys=True), flush=True)
                if lock_recovery.get("status") != "SAFE":
                    return {"status":"SAFE_HOLD","reason":"COPYTOP_CYCLE_ALREADY_RUNNING",
                            "lock_recovery":lock_recovery,"worker_activity":activity,
                            "account_flat":account_flat,"orders_submitted":0,
                            "execution_enabled":bool(self.execute_enabled)}
            except Exception as exc:
                return {"status":"SAFE_HOLD","reason":"STALE_LOCK_RECOVERY_VERIFICATION_FAILED",
                        "error_type":type(exc).__name__,"orders_submitted":0,
                        "execution_enabled":bool(self.execute_enabled)}
        with self.db() as conn:
            active_cycle = conn.execute("SELECT value FROM hl_mirror_meta WHERE key='stage2_copy_cycle_lock'").fetchone()
            if active_cycle and active_cycle["value"]:
                return {"status":"SAFE_HOLD","reason":"COPYTOP_CYCLE_ALREADY_RUNNING",
                        "orders_submitted":0,"execution_enabled":bool(self.execute_enabled)}
            acquire_lock(conn, "stage2_copy_cycle_lock", cycle_token, ttl_seconds=300)
        heartbeat_stop = threading.Event()
        def heartbeat_loop():
            while not heartbeat_stop.wait(60):
                try:
                    self._refresh_cycle_lock(cycle_token)
                except Exception as heartbeat_error:
                    print("COPYTOP_CYCLE_HEARTBEAT_ERROR:" + type(heartbeat_error).__name__, flush=True)
                    return
        heartbeat_thread = threading.Thread(target=heartbeat_loop, name="stage2-copy-lock-heartbeat", daemon=True)
        heartbeat_thread.start()
        try:
            print("COPYTOP_CYCLE_LOCK_ACQUIRED", flush=True)
            if not hasattr(self, "_stage2_basket"):
                self._stage2_basket = DeribitLeaderBasket(self)
            print("COPYTOP_BASKET_CYCLE_START", flush=True)
            result = self._stage2_basket.cycle()
            print("COPYTOP_BASKET_CYCLE_DONE:" + str(result.get("status")), flush=True)
            if result.get("status") in {"SAFE_HOLD", "SAFE_HOLD_ON_DATA_ERROR"}:
                diagnostic = {key: result.get(key) for key in
                    ("status", "reason", "intent_id", "instrument", "error_type",
                     "error_code", "error_detail", "orders_submitted")}
                from independent_radar.deribit_journal import sanitize_error_text
                diagnostic["error_code"] = sanitize_error_text(diagnostic.get("error_code"), limit=120)
                diagnostic["error_detail"] = sanitize_error_text(diagnostic.get("error_detail"))
                print("COPYTOP_DERIBIT_CYCLE_RESULT:" +
                      json.dumps(diagnostic, ensure_ascii=False, sort_keys=True), flush=True)
            return result
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=2)
            with self.db() as conn:
                release_lock(conn, "stage2_copy_cycle_lock", cycle_token)

    def dashboard_html(self):
        summary = self.summary()
        leader = next((x for x in summary["leaders"] if x["wallet"] == summary["active_wallet"]), None)
        leader_text = (leader["label"] + " · " + leader["wallet"] + " · Score " + str(leader["score"])) if leader else "تریدر واجد شرایط فعال ثبت نشده است."
        decisions = "".join(
            "<tr><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                html.escape(str(item.get("name") or "—")),
                html.escape(str(item.get("wallet") or "—")),
                html.escape(str(item.get("decision") or "UNKNOWN")),
            ) for item in summary.get("leader_decisions", [])
        ) or "<tr><td colspan='3'>هنوز تصمیمی برای تریدرها ثبت نشده است.</td></tr>"
        positions = "".join(
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>".format(
                row["coin"], row["instrument_name"], row["side"], row["target_amount"]
            ) for row in summary["mirrored_positions"]
        ) or "<tr><td colspan='4'>پوزیشن کپی‌شده‌ای ثبت نشده است.</td></tr>"
        fills = "".join(
            "<tr><td>{}</td><td>{}</td><td>{}</td><td>{} {}</td></tr>".format(
                row["coin"], row["direction"], row["price"],
                row["realized_pnl"], row["pnl_currency"]
            ) for row in summary["fills"]
        ) or "<tr><td colspan='4'>Fill ثبت‌شده‌ای موجود نیست.</td></tr>"
        return (
            "<section id='hyperliquid-deribit-mirror' dir='rtl'>"
            "<h3>Hyperliquid → Deribit Testnet · Copy Mirror</h3>"
            "<p>Mode: <b>{}</b> · Copy: <b>{}x</b> · سقف هر پوزیشن: <b>USD {}</b> · FIRE AT <b>2 L</b> · Poll: <b>60s</b></p>"
            "<p>تریدر منتخب: <b>{}</b></p>"
            "<h4>دلایل انتخاب / رد ۱۰ تریدر برتر</h4><table><thead><tr><th>نام</th><th>والت</th><th>نتیجه</th></tr></thead><tbody>{}</tbody></table>"
            "<h4>پوزیشن‌های همگام‌شده</h4><table><thead><tr><th>نماد</th><th>قرارداد Deribit</th><th>جهت</th><th>مقدار قرارداد</th></tr></thead><tbody>{}</tbody></table>"
            "<h4>Fill و سود/زیان تحقق‌یافته از Deribit</h4><table><thead><tr><th>نماد</th><th>جهت</th><th>قیمت</th><th>PnL / ارز</th></tr></thead><tbody>{}</tbody></table>"
            "<p>انتساب PnL: <b>basket-only</b>؛ سود/زیان تحقق‌یافته به لیدر مجزا نسبت داده نمی‌شود. بدون SL/TP مستقل؛ خروج تابع تغییر پوزیشن تریدر اصلی است. اجرای سفارش فقط با قفل صریح Deribit Testnet فعال می‌شود.</p>"
            "</section>"
        ).format(summary["mode"], summary["copy_multiplier"], summary["max_position_usd"],
                 leader_text, decisions, positions, fills)

    def summary(self):
        with self.db() as c:
            active = c.execute("SELECT value FROM hl_mirror_meta WHERE key='active_wallet'").fetchone()
            decisions_row = c.execute("SELECT value FROM hl_mirror_meta WHERE key='last_leader_decisions'").fetchone()
            try:
                leader_decisions = json.loads(decisions_row["value"]) if decisions_row else []
            except (TypeError, ValueError):
                leader_decisions = []
            leaders = [dict(r) for r in c.execute(
                "SELECT wallet,label,status,loss_streak,score,updated_at FROM hl_mirror_leaders ORDER BY score DESC"
            )]
            positions = [dict(r) for r in c.execute("SELECT * FROM hl_deribit_positions ORDER BY coin")]
            events = [dict(r) for r in c.execute(
                "SELECT event_key,wallet,coin,action,status,created_at FROM hl_mirror_events ORDER BY created_at DESC LIMIT 50"
            )]
            fills = [dict(r) for r in c.execute(
                "SELECT trade_id,wallet,coin,instrument_name,order_id,direction,amount,price,realized_pnl,pnl_currency,fee,fee_currency,traded_at FROM hl_deribit_fills ORDER BY traded_at DESC LIMIT 50"
            )]
        return {
            "mode": "DERIBIT_TESTNET" if self.execute_enabled else "READ_ONLY",
            "storage_backend": self.storage_backend,
            "pnl_attribution": "basket-only",
            "execution_gate_error": self.execution_gate_error,
            "active_wallet": active["value"] if active else "",
            "leaders": leaders, "leader_decisions": leader_decisions,
            "mirrored_positions": positions, "events": events, "fills": fills,
            "copy_multiplier": str(self.copy_multiplier), "max_position_usd": str(self.max_position_usd),
            "independent_sl_tp": False,
        }
