"""Read-only Hyperliquid -> Deribit Testnet sizing preview with Turso readback.

This script never calls private/buy or private/sell. It requires the Deribit
order gate to be false and records only proposed, validated quantities.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from crypto_super_radar.database import storage_backend
from copytop_hyperliquid_mirror import CopyTopHyperliquidMirror
from deribit_testnet_executor import DeribitTestnetExecutor, TESTNET_WS_URL
from independent_radar.deribit_leader_basket import DeribitLeaderBasket, MAX_LEADERS


CURRENCIES = ("BTC", "ETH", "USDC", "USDT")
MAX_ORDER_USD = Decimal("50")
COPY_MULTIPLIER = Decimal("0.25")


def _d(value):
    result = Decimal(str(value if value is not None else "0"))
    if not result.is_finite():
        raise ValueError("NON_FINITE_AMOUNT")
    return result


def _account_flat(executor):
    positions, open_orders = [], []
    for currency in CURRENCIES:
        for kind in ("future", "option"):
            for row in executor.get_positions(currency, kind):
                size = _d(row.get("size"))
                if size:
                    positions.append({
                        "instrument_name": row.get("instrument_name"),
                        "currency": currency, "kind": kind, "size": str(size),
                    })
        rows = executor._rpc(
            "private/get_open_orders_by_currency",
            {"currency": currency, "kind": "future"},
            authenticated=True,
        )
        if not isinstance(rows, list):
            raise RuntimeError("DERIBIT_OPEN_ORDERS_RESPONSE_INVALID")
        open_orders.extend({
            "instrument_name": row.get("instrument_name"),
            "order_id": row.get("order_id"),
            "order_state": row.get("order_state"),
        } for row in rows)
    return positions, open_orders


def _journal_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_dry_run_runs(
        run_id TEXT PRIMARY KEY, status TEXT NOT NULL, leaders_seen INTEGER NOT NULL,
        eligible_leaders INTEGER NOT NULL, source_legs INTEGER NOT NULL,
        proposed_orders INTEGER NOT NULL, orders_submitted INTEGER NOT NULL,
        summary_json TEXT NOT NULL, created_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS hl_deribit_dry_run_orders(
        run_id TEXT NOT NULL, instrument_name TEXT NOT NULL, side TEXT NOT NULL,
        normalized_amount TEXT NOT NULL, usd_value TEXT NOT NULL,
        settlement_currency TEXT NOT NULL, mark_price TEXT NOT NULL,
        source_wallets_json TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(run_id,instrument_name))""")


def main():
    if storage_backend() != "TURSO_CLOUD_SQLITE":
        raise RuntimeError("DURABLE_TURSO_STORAGE_REQUIRED")
    if os.getenv("DERIBIT_TESTNET_ORDERS_ENABLED", "").strip().lower() != "false":
        raise RuntimeError("DRY_RUN_REQUIRES_DERIBIT_ORDERS_DISABLED")
    if "test.deribit.com" not in TESTNET_WS_URL:
        raise RuntimeError("DERIBIT_TESTNET_ENDPOINT_NOT_PINNED")

    executor = DeribitTestnetExecutor(
        orders_enabled=False,
        instrument_map={
            "BTC": "BTC-PERPETUAL", "ETH": "ETH-PERPETUAL",
            "SOL": "SOL_USDC-PERPETUAL", "XRP": "XRP_USDC-PERPETUAL",
        },
        max_order_usd=str(MAX_ORDER_USD),
        copy_multiplier=str(COPY_MULTIPLIER),
    )
    if executor.orders_enabled is not False:
        raise RuntimeError("DRY_RUN_EXECUTOR_ORDER_GATE_NOT_CLOSED")

    rpc_methods = []
    original_rpc = executor._rpc

    def guarded_rpc(method, params=None, authenticated=False):
        if method in {"private/buy", "private/sell"}:
            raise RuntimeError("DRY_RUN_ORDER_RPC_FORBIDDEN")
        rpc_methods.append(str(method))
        for attempt in range(4):
            try:
                return original_rpc(method, params, authenticated=authenticated)
            except RuntimeError as exc:
                # Retry only idempotent public market-data calls on explicit
                # rate-limit responses. Never replay any private method.
                if (not str(method).startswith("public/")
                        or "DERIBIT_API_REJECTED_10028" not in str(exc)
                        or attempt == 3):
                    raise
                time.sleep(2 ** attempt)

    executor._rpc = guarded_rpc

    # Cache immutable instrument/ticker snapshots for this single dry-run.
    # amount_for_usd(), normalize_order_amount(), and order_notional_usd()
    # otherwise repeat identical public requests and can hit Deribit rate limits.
    details_cache, ticker_cache, fx_cache = {}, {}, {}
    original_details = executor.instrument_details
    original_ticker = executor.ticker
    original_fx = executor._currency_usd_rate

    def cached_details(instrument):
        if instrument not in details_cache:
            details_cache[instrument] = original_details(instrument)
        return details_cache[instrument]

    def cached_ticker(instrument):
        if instrument not in ticker_cache:
            ticker_cache[instrument] = original_ticker(instrument)
        return ticker_cache[instrument]

    def cached_fx(currency):
        key = str(currency or "").upper()
        if key not in fx_cache:
            fx_cache[key] = original_fx(key)
        return fx_cache[key]

    executor.instrument_details = cached_details
    executor.ticker = cached_ticker
    executor._currency_usd_rate = cached_fx

    db_path = os.getenv(
        "INDEPENDENT_RADAR_MIRROR_DB_PATH",
        "./independent_radar_data/smart_wallet_mirror.sqlite3",
    )
    mirror = CopyTopHyperliquidMirror(
        db_path, executor=executor, execute_enabled=False,
        copy_multiplier=str(COPY_MULTIPLIER), max_position_usd=str(MAX_ORDER_USD),
        max_leaders=10, require_durable_storage=True,
    )
    if mirror.execute_enabled or executor.orders_enabled:
        raise RuntimeError("DRY_RUN_COPY_EXECUTION_GATE_NOT_CLOSED")
    basket = DeribitLeaderBasket(mirror)
    run_id = "dryrun-" + uuid.uuid4().hex
    stamp = datetime.now(timezone.utc).isoformat()

    try:
        executor.authenticate()
        positions, open_orders = _account_flat(executor)
        if positions or open_orders:
            raise RuntimeError("DERIBIT_ACCOUNT_NOT_FLAT_FOR_DRY_RUN")
        with mirror.db() as conn:
            locks = [dict(row) for row in conn.execute(
                "SELECT key,value FROM hl_mirror_meta WHERE key IN "
                "('stage2_copy_test_lock','stage2_copy_cycle_lock') AND value<>''"
            ).fetchall()]
        if locks:
            raise RuntimeError("COPYTOP_LOCK_PRESENT_DURING_DRY_RUN")
        if basket.allocations():
            raise RuntimeError("EXISTING_VIRTUAL_ALLOCATIONS_REQUIRE_RECONCILIATION")

        leaders = mirror.leaderboard()
        profiles, decisions = [], []
        for row in leaders[:10]:
            wallet = str(row.get("address") or "").lower()
            if not wallet:
                decisions.append({"wallet": "", "decision": "REJECTED_WALLET_MISSING"})
                continue
            data = mirror.official_trader_profile(wallet, row)
            if not isinstance(data, dict) or (data.get("live") or {}).get("degraded") is True:
                raise RuntimeError("HYPERLIQUID_PROFILE_UNAVAILABLE")
            reason = mirror._eligibility_reason(row, data)
            if (mirror._leader_state(wallet) or {}).get("status") == "FIRED":
                reason = "REJECTED_FIRED_AFTER_TWO_CONSECUTIVE_LOSSES"
            decisions.append({"wallet": wallet, "decision": reason})
            if reason == "ELIGIBLE":
                profiles.append((row, data, None))

        selected = basket.rank_eligible(profiles, MAX_LEADERS)
        legs, net = [], {}
        for row, data, _ in selected:
            wallet = str(row.get("address") or "").lower()
            source_positions = mirror._profile_positions(data)
            for coin, source in sorted(source_positions.items()):
                instrument = mirror._instrument(coin)
                if not instrument:
                    continue
                allocation_usd = min(
                    _d(source.get("value_usd")) * COPY_MULTIPLIER,
                    MAX_ORDER_USD,
                )
                if allocation_usd <= 0:
                    continue
                raw_amount = executor.amount_for_usd(coin, allocation_usd)
                normalized = executor.normalize_order_amount(instrument, raw_amount)
                usd_value = executor.order_notional_usd(instrument, normalized)
                if normalized <= 0 or normalized > raw_amount:
                    raise RuntimeError("DRY_RUN_AMOUNT_NORMALIZATION_INVALID")
                if usd_value > MAX_ORDER_USD:
                    raise RuntimeError("DRY_RUN_PER_LEADER_ORDER_USD_CAP_EXCEEDED")
                details = executor.instrument_details(instrument)
                ticker = executor.ticker(instrument)
                mark = _d(ticker.get("mark_price") or ticker.get("last_price"))
                side = "buy" if _d(source.get("size")) > 0 else "sell"
                signed = normalized if side == "buy" else -normalized
                legs.append({
                    "wallet": wallet, "coin": coin, "instrument_name": instrument,
                    "side": side, "normalized_amount": str(normalized),
                    "usd_value": str(usd_value),
                    "settlement_currency": str(details.get("settlement_currency") or ""),
                    "mark_price": str(mark),
                })
                net.setdefault(instrument, {"signed": Decimal("0"), "wallets": set()})
                net[instrument]["signed"] += signed
                net[instrument]["wallets"].add(wallet)

        orders = []
        for instrument, item in sorted(net.items()):
            signed = item["signed"]
            if signed == 0:
                continue
            amount = executor.normalize_order_amount(instrument, abs(signed))
            usd_value = executor.order_notional_usd(instrument, amount)
            if usd_value > MAX_ORDER_USD:
                raise RuntimeError("DRY_RUN_NET_ORDER_USD_CAP_EXCEEDED")
            details = executor.instrument_details(instrument)
            ticker = executor.ticker(instrument)
            orders.append({
                "instrument_name": instrument,
                "side": "buy" if signed > 0 else "sell",
                "normalized_amount": str(amount),
                "usd_value": str(usd_value),
                "settlement_currency": str(details.get("settlement_currency") or ""),
                "mark_price": str(_d(ticker.get("mark_price") or ticker.get("last_price"))),
                "source_wallets": sorted(item["wallets"]),
            })

        status = "DRY_RUN_COMPLETE" if orders else "NO_ELIGIBLE_ORDER_PROPOSALS"
        summary = {
            "status": status, "leaders_seen": len(leaders),
            "eligible_leaders": len(selected), "source_legs": len(legs),
            "proposed_orders": len(orders), "orders_submitted": 0,
            "execution_enabled": False, "deribit_positions": 0,
            "deribit_open_orders": 0, "rpc_order_methods": [
                method for method in rpc_methods if method in {"private/buy", "private/sell"}
            ],
            "leader_decisions": decisions,
        }
        with mirror.db() as conn:
            _journal_schema(conn)
            conn.execute(
                "INSERT INTO hl_deribit_dry_run_runs VALUES(?,?,?,?,?,?,?,?,?)",
                (run_id, status, len(leaders), len(selected), len(legs),
                 len(orders), 0, json.dumps(summary, sort_keys=True), stamp),
            )
            for order in orders:
                conn.execute(
                    "INSERT INTO hl_deribit_dry_run_orders VALUES(?,?,?,?,?,?,?,?,?)",
                    (run_id, order["instrument_name"], order["side"],
                     order["normalized_amount"], order["usd_value"],
                     order["settlement_currency"], order["mark_price"],
                     json.dumps(order["source_wallets"], sort_keys=True), stamp),
                )

        with mirror.db() as conn:
            run = conn.execute(
                "SELECT * FROM hl_deribit_dry_run_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            readback = [dict(row) for row in conn.execute(
                "SELECT instrument_name,side,normalized_amount,usd_value,"
                "settlement_currency,mark_price,source_wallets_json "
                "FROM hl_deribit_dry_run_orders WHERE run_id=? ORDER BY instrument_name",
                (run_id,),
            ).fetchall()]
        if not run or len(readback) != len(orders):
            raise RuntimeError("DRY_RUN_TURSO_READBACK_MISMATCH")
        if int(run["orders_submitted"]) != 0:
            raise RuntimeError("DRY_RUN_ORDER_SUBMISSION_COUNT_NONZERO")
        if any(method in {"private/buy", "private/sell"} for method in rpc_methods):
            raise RuntimeError("DRY_RUN_ORDER_RPC_WAS_CALLED")

        print("COPYTOP_DERIBIT_DRY_RUN=" + json.dumps({
            "run_id": run_id, **summary,
            "journal_rows": len(readback),
            "turso_readback": "VERIFIED",
            "orders_submitted": 0,
        }, ensure_ascii=False, sort_keys=True), flush=True)
        return 0
    finally:
        executor.close()


if __name__ == "__main__":
    raise SystemExit(main())
