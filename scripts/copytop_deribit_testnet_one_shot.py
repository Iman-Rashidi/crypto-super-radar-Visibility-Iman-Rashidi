"""One-shot synthetic CopyTop -> Deribit Testnet lifecycle with durable Turso evidence.

A synthetic leader is baselined, then given one minimum-contract BTC position,
then flattened. The exchange orders are real Deribit TESTNET orders only.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal

from copytop_hyperliquid_mirror import CopyTopHyperliquidMirror
from crypto_super_radar.database import storage_backend
from deribit_testnet_executor import TESTNET_WS_URL
from independent_radar.deribit_leader_basket import DeribitLeaderBasket
from independent_radar.deribit_journal import ensure_journal_tables, acquire_lock, release_lock, has_unresolved_execution_intents, sanitize_error_text


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self.body


class SyntheticLeaderSession:
    """Mock only the source feed; the Deribit executor remains real Testnet."""

    def __init__(self, wallet, position_value_usd):
        self.wallet = wallet
        self.position_value_usd = Decimal(str(position_value_usd))
        self.state_number = 0
        self.fill_time_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    def get(self, url, params=None, timeout=None, headers=None):
        if not url.endswith("/hyperliquid/traders"):
            raise AssertionError("Unexpected source endpoint")
        return FakeResponse({"traders": [{
            "address": self.wallet,
            "displayName": "Synthetic Issue-115 Test Leader",
            "pnl": 100000,
            "score": 95,
            "maxDd30dPct": 5,
            "leverageUsual": 1,
        }]})

    def post(self, url, json=None, timeout=None, headers=None):
        if url != "https://api.hyperliquid.xyz/info":
            raise AssertionError("Unexpected Hyperliquid endpoint")
        if json.get("type") == "clearinghouseState":
            self.state_number += 1
            if self.state_number == 2:
                mark = Decimal("60000")
                size = self.position_value_usd / mark
                positions = [{
                    "position": {
                        "coin": "BTC",
                        "szi": str(size),
                        "positionValue": str(self.position_value_usd),
                        "entryPx": str(mark),
                        "leverage": {"type": "cross", "value": 1},
                    },
                    "type": "oneWay",
                }]
            else:
                positions = []
            return FakeResponse({"assetPositions": positions})
        if json.get("type") == "userFills":
            return FakeResponse([{
                "time": self.fill_time_ms,
                "coin": "BTC",
                "side": "A",
                "dir": "Close Long",
                "px": "60000",
                "sz": "0.001",
                "closedPnl": "1",
            }])
        raise AssertionError("Unexpected Hyperliquid info request type")


def emit(payload):
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True), flush=True)


def main():
    if os.getenv("ALLOW_LEGACY_LOCK_RECOVERY") != "1":
        raise RuntimeError("LEGACY_LOCK_RECOVERY_EXPLICIT_GATE_REQUIRED")
    if os.getenv("CONFIRM_COPYTOP_TESTNET_ORDER") != "YES":
        raise RuntimeError("COPYTOP_TESTNET_CONFIRMATION_MISSING")
    if os.getenv("DERIBIT_TESTNET_COPY_ENABLED", "").lower() != "true":
        raise RuntimeError("DERIBIT_TESTNET_COPY_GATE_CLOSED")
    if os.getenv("DERIBIT_TESTNET_ORDERS_ENABLED", "").lower() != "true":
        raise RuntimeError("DERIBIT_TESTNET_ORDER_GATE_CLOSED")
    if storage_backend() != "TURSO_CLOUD_SQLITE":
        raise RuntimeError("DURABLE_TURSO_STORAGE_REQUIRED")
    if "test.deribit.com" not in TESTNET_WS_URL:
        raise RuntimeError("DERIBIT_TESTNET_ENDPOINT_NOT_PINNED")

    run_key = os.getenv("COPYTOP_TEST_RUN_KEY", "").strip()
    if not run_key:
        raise RuntimeError("COPYTOP_TEST_RUN_KEY_MISSING")
    wallet = "0x" + ("0" * 37) + "115"
    db_path = os.getenv("INDEPENDENT_RADAR_MIRROR_DB_PATH", "./independent_radar_data/smart_wallet_mirror.sqlite3")
    mirror = CopyTopHyperliquidMirror(
        db_path,
        session=SyntheticLeaderSession(wallet, "40"),
        execute_enabled=True,
        api_request_interval=0,
        sleeper=lambda _: None,
    )
    executor = mirror.executor
    with mirror.db() as bootstrap_conn:
        ensure_journal_tables(bootstrap_conn)
    lock_token = "one-shot-" + run_key
    started_at = datetime.now(timezone.utc).isoformat()
    lock_acquired = False
    orders_started = False

    def save_run(status, payload):
        with mirror.db() as conn:
            conn.execute("""UPDATE hl_copy_test_runs SET status=?,result_json=?,updated_at=?
                WHERE run_key=?""",
                (status, json.dumps(payload, ensure_ascii=False, sort_keys=True),
                 datetime.now(timezone.utc).isoformat(), run_key))

    try:
        if not mirror.execute_enabled:
            raise RuntimeError(mirror.execution_gate_error or "COPY_EXECUTION_NOT_ENABLED")
        if not executor.client_id or not executor.client_secret:
            raise RuntimeError("DERIBIT_TESTNET_CREDENTIALS_MISSING")

        basket = DeribitLeaderBasket(mirror)
        with mirror.db() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS hl_copy_test_runs(
                run_key TEXT PRIMARY KEY, status TEXT NOT NULL, result_json TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            prior = conn.execute("SELECT status,result_json FROM hl_copy_test_runs WHERE run_key=?",
                                 (run_key,)).fetchone()
            if prior:
                emit({"status": "DUPLICATE_SKIPPED", "run_key": run_key,
                      "prior_status": prior["status"]})
                return 0
            acquire_lock(conn, "stage2_copy_test_lock", lock_token, ttl_seconds=900)
            conn.execute("INSERT INTO hl_copy_test_runs VALUES(?,?,?,?,?)",
                (run_key, "RUNNING", "{}", started_at, started_at))
            previous_meta = {}
            for meta_key in ("active_wallet", "mirror_armed", "stage2_basket_armed"):
                meta_row = conn.execute("SELECT value FROM hl_mirror_meta WHERE key=?", (meta_key,)).fetchone()
                previous_meta[meta_key] = meta_row["value"] if meta_row else None
            lock_acquired = True
            conn.execute("""INSERT INTO hl_mirror_meta(key,value)
                VALUES('stage2_basket_armed','0')
                ON CONFLICT(key) DO UPDATE SET value='0'""")

        mirror._one_shot_lock_token = lock_token
        emit({"stage":"TEST_LOCK_ACQUIRED","run_key":run_key})
        # Wait for the distributed cycle lease to clear; never race an already-running HF poll.
        lease_deadline = time.monotonic() + 240
        while True:
            with mirror.db() as conn:
                active_cycle = conn.execute("SELECT value FROM hl_mirror_meta WHERE key='stage2_copy_cycle_lock'").fetchone()
            if not active_cycle or not active_cycle["value"]:
                break
            if time.monotonic() >= lease_deadline:
                raise RuntimeError("EXISTING_COPY_CYCLE_DID_NOT_RELEASE_LOCK")
            time.sleep(2)

        emit({"stage":"DISTRIBUTED_CYCLE_LEASE_CLEARED"})
        if basket.allocations():
            raise RuntimeError("EXISTING_VIRTUAL_ALLOCATIONS_PRESENT")
        with mirror.db() as conn:
            existing_positions = conn.execute("SELECT COUNT(*) FROM hl_deribit_positions").fetchone()[0]
        if existing_positions:
            raise RuntimeError("EXISTING_DERIBIT_LEDGER_POSITIONS_PRESENT")
        with mirror.db() as conn:
            unresolved_intents = has_unresolved_execution_intents(conn)
        if unresolved_intents:
            raise RuntimeError("UNRESOLVED_DERIBIT_EXECUTION_INTENT_PRESENT")
        for instrument in set(executor.instrument_map.values()):
            actual = Decimal(str(executor.get_position(instrument).get("size") or "0"))
            if actual != 0:
                raise RuntimeError("DERIBIT_TESTNET_POSITION_NOT_FLAT")

        emit({"stage":"DERIBIT_PREFLIGHT_FLAT_AND_TURSO_CLEAN"})
        instrument = executor.instrument_map["BTC"]
        details = executor.instrument_details(instrument)
        minimum_amount = Decimal(str(details.get("min_trade_amount") or "0"))
        if minimum_amount <= 0:
            raise RuntimeError("DERIBIT_MINIMUM_AMOUNT_UNAVAILABLE")
        minimum_notional = Decimal(str(executor.order_notional_usd(instrument, minimum_amount)))
        if minimum_notional <= 0 or minimum_notional > Decimal("50"):
            raise RuntimeError("DERIBIT_MINIMUM_ORDER_OUTSIDE_50_USD_CAP")
        source_value = minimum_notional / Decimal("0.25")
        calculated = Decimal(str(executor.amount_for_usd("BTC", minimum_notional)))
        if calculated != minimum_amount:
            raise RuntimeError("MINIMUM_ORDER_SIZING_MISMATCH")

        # Synthetic leader sequence: empty baseline -> one long leg -> flat.
        emit({"stage":"SYNTHETIC_LEADER_SNAPSHOT_START"})
        baseline = mirror.cycle()
        if baseline.get("status") not in {"BASELINE_RECORDED_NO_CHASE", "MIRROR_ARMED_BASELINE_RECORDED_NO_CHASE"}:
            raise RuntimeError("SYNTHETIC_LEADER_BASELINE_FAILED:" + str(baseline.get("status")))

        emit({"stage":"SYNTHETIC_LEADER_SNAPSHOT_RECORDED","status":baseline.get("status")})
        mirror.session.position_value_usd = source_value
        orders_started = True
        emit({"stage":"SYNTHETIC_ENTRY_CYCLE_START"})
        opened = mirror.cycle()
        if opened.get("status") != "MIRROR_CYCLE_COMPLETE" or opened.get("orders_submitted") != 1:
            emit({"stage":"SYNTHETIC_COPY_ENTRY_FAILED",
                  "reason":opened.get("reason") or opened.get("status"),
                  "error_code":sanitize_error_text(opened.get("error_code")),
                  "error_detail":sanitize_error_text(opened.get("error_detail")),
                  "intent_id":opened.get("intent_id"),"instrument":opened.get("instrument")})
            raise RuntimeError("SYNTHETIC_COPY_ENTRY_FAILED:" + str(opened.get("reason") or opened.get("status")))
        entry_change = (opened.get("position_changes") or [{}])[0]
        entry_order_id = entry_change.get("order_id")
        if not entry_order_id:
            raise RuntimeError("ENTRY_ORDER_ID_MISSING")
        emit({"stage":"SYNTHETIC_ENTRY_ORDER_ACKNOWLEDGED","order_id":entry_order_id})
        actual_open = Decimal(str(executor.get_position(instrument).get("size") or "0"))
        if actual_open == 0:
            raise RuntimeError("ENTRY_POSITION_NOT_VISIBLE_ON_DERIBIT")

        mirror.session.state_number = 2
        # The third clearinghouseState request represents the leader closing its source leg.
        emit({"stage":"SYNTHETIC_EXIT_CYCLE_START"})
        closed = mirror.cycle()
        if closed.get("status") != "MIRROR_CYCLE_COMPLETE" or closed.get("orders_submitted") != 1:
            raise RuntimeError("SYNTHETIC_COPY_EXIT_FAILED:" + str(closed.get("reason") or closed.get("status")))
        close_change = (closed.get("position_changes") or [{}])[0]
        close_order_id = close_change.get("order_id")
        if not close_order_id or not close_change.get("reduce_only"):
            raise RuntimeError("REDUCE_ONLY_CLOSE_NOT_CONFIRMED")
        emit({"stage":"SYNTHETIC_EXIT_ORDER_ACKNOWLEDGED","order_id":close_order_id})
        actual_final = Decimal(str(executor.get_position(instrument).get("size") or "0"))
        if actual_final != 0:
            raise RuntimeError("DERIBIT_TESTNET_POSITION_NOT_FLAT_AFTER_CLOSE")

        emit({"stage":"TURSO_READBACK_START"})
        with mirror.db() as conn:
            intents = [dict(x) for x in conn.execute("""SELECT intent_id,status FROM hl_deribit_execution_intents
                WHERE created_at>=? ORDER BY created_at""", (started_at,))]
            order_rows = [dict(x) for x in conn.execute("""SELECT instrument_name,order_id,status,
                amount,reduce_only,filled_amount FROM hl_deribit_execution_orders
                WHERE intent_id IN (SELECT intent_id FROM hl_deribit_execution_intents WHERE created_at>=?)
                ORDER BY updated_at""", (started_at,))]
            allocations_left = conn.execute("SELECT COUNT(*) FROM hl_deribit_leader_allocations").fetchone()[0]
            exchange_ledger_left = conn.execute("SELECT COUNT(*) FROM hl_deribit_positions").fetchone()[0]
        if len(intents) != 2 or any(x["status"] not in {"COMPLETE","COMPLETE_RECOVERED"} for x in intents):
            raise RuntimeError("TURSO_EXECUTION_INTENT_READBACK_FAILED")
        if len(order_rows) != 2 or any(x["status"] != "FILLED" or not x["order_id"] for x in order_rows):
            raise RuntimeError("TURSO_EXECUTION_JOURNAL_READBACK_FAILED")
        if any(Decimal(str(x["amount"])) != minimum_amount for x in order_rows):
            raise RuntimeError("DERIBIT_ORDER_NOT_AT_MINIMUM_CONTRACT_SIZE")
        if sum(int(x["reduce_only"]) for x in order_rows) != 1 or allocations_left != 0 or exchange_ledger_left != 0:
            raise RuntimeError("TURSO_RECONCILIATION_READBACK_FAILED")
        if {x["order_id"] for x in order_rows} != {entry_order_id, close_order_id}:
            raise RuntimeError("ORDER_ID_READBACK_MISMATCH")
        result = {
            "status": "COPYTOP_TESTNET_ROUNDTRIP_COMPLETE",
            "run_key": run_key,
            "storage_backend": storage_backend(),
            "source": "synthetic Hyperliquid leader (mocked source feed)",
            "instrument": instrument,
            "minimum_contract_amount": str(minimum_amount),
            "order_notional_usd": str(minimum_notional),
            "synthetic_source_position_value_usd": str(source_value),
            "entry_order_id": entry_order_id,
            "entry_reduce_only": False,
            "close_order_id": close_order_id,
            "close_reduce_only": True,
            "journal_intents": intents,
            "journal_orders": order_rows,
            "final_deribit_position": str(actual_final),
            "virtual_allocations_remaining": int(allocations_left),
            "pnl_attribution": "basket-only",
        }
        # Remove the synthetic source identity and restore the pre-test global mirror metadata.
        with mirror.db() as conn:
            conn.execute("DELETE FROM hl_source_positions WHERE wallet=?", (wallet,))
            conn.execute("DELETE FROM hl_mirror_leaders WHERE wallet=?", (wallet,))
            conn.execute("DELETE FROM hl_mirror_fills WHERE wallet=?", (wallet,))
            conn.execute("DELETE FROM hl_mirror_meta WHERE key=?", ("baseline:" + wallet,))
            for meta_key, meta_value in previous_meta.items():
                if meta_value is None:
                    conn.execute("DELETE FROM hl_mirror_meta WHERE key=?", (meta_key,))
                else:
                    conn.execute("""INSERT INTO hl_mirror_meta(key,value) VALUES(?,?)
                        ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (meta_key,meta_value))
        save_run("COMPLETED", result)
        with mirror.db() as conn:
            conn.execute("DELETE FROM hl_mirror_meta WHERE key='stage2_copy_test_lock' AND value=?",
                         (lock_token,))
        completed = True
        emit(result)
        return 0
    except Exception as exc:
        lock_retained = bool(lock_acquired)
        if lock_acquired and not orders_started:
            # No exchange submission was attempted: restore normal mirror service after preflight failure.
            try:
                with mirror.db() as conn:
                    conn.execute("DELETE FROM hl_source_positions WHERE wallet=?", (wallet,))
                    conn.execute("DELETE FROM hl_mirror_leaders WHERE wallet=?", (wallet,))
                    conn.execute("DELETE FROM hl_mirror_fills WHERE wallet=?", (wallet,))
                    conn.execute("DELETE FROM hl_mirror_meta WHERE key=?", ("baseline:" + wallet,))
                    for meta_key, meta_value in previous_meta.items():
                        if meta_value is None:
                            conn.execute("DELETE FROM hl_mirror_meta WHERE key=?", (meta_key,))
                        else:
                            conn.execute("""INSERT INTO hl_mirror_meta(key,value) VALUES(?,?)
                                ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (meta_key,meta_value))
                    conn.execute("DELETE FROM hl_mirror_meta WHERE key='stage2_copy_test_lock' AND value=?",
                                 (lock_token,))
                lock_retained = False
            except Exception:
                lock_retained = True
        latest_failure = {}
        try:
            with mirror.db() as conn:
                ensure_journal_tables(conn)
                row = conn.execute("""SELECT intent_id,status,error_code,error_detail,updated_at
                    FROM hl_deribit_execution_intents
                    WHERE updated_at>=? AND error_code<>''
                    ORDER BY updated_at DESC LIMIT 1""", (started_at,)).fetchone()
                if row:
                    latest_failure = dict(row)
        except Exception:
            latest_failure = {}
        payload = {"status": "SAFE_HOLD", "run_key": run_key,
                   "reason": sanitize_error_text(str(exc), limit=500),
                   "error_code": sanitize_error_text(latest_failure.get("error_code") or str(exc).split(":")[0], limit=120),
                   "error_detail": sanitize_error_text(latest_failure.get("error_detail") or latest_failure.get("error_code") or ""),
                   "intent_id": latest_failure.get("intent_id"),
                   "lock_retained": lock_retained}
        try:
            save_run("SAFE_HOLD", payload)
        except Exception:
            pass
        emit(payload)
        raise
    finally:
        try:
            executor.close()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        print("COPYTOP_TESTNET_ONE_SHOT_FAILED:" + type(error).__name__, file=sys.stderr)
        raise
