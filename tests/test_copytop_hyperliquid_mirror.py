import tempfile
import unittest
from unittest.mock import patch
import requests
from datetime import datetime, timezone, timedelta
from decimal import Decimal

from copytop_hyperliquid_mirror import CopyTopHyperliquidMirror


WALLET_A = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
WALLET_B = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


class FakeResponse:
    def __init__(self, body):
        self.body = body
    def raise_for_status(self):
        return None
    def json(self):
        return self.body


class FakeSession:
    def __init__(self, profiles):
        self.profiles = profiles
        self.calls = []
        self.post_calls = []
    def get(self, url, params=None, timeout=None, headers=None):
        self.calls.append(url)
        if url.endswith("/hyperliquid/traders"):
            return FakeResponse({"traders": [
                {
                    "address": wallet, "pnl": 100000,
                    "score": self.profiles[wallet].get("profile", {}).get("metrics", {}).get("score", 90),
                    "maxDd30dPct": self.profiles[wallet].get("profile", {}).get("metrics", {}).get("maxDd30dPct", 8),
                }
                for wallet in self.profiles
            ]})
        wallet = url.rsplit("/", 1)[-1]
        return FakeResponse(self.profiles[wallet])
    def post(self, url, json=None, timeout=None, headers=None):
        self.post_calls.append({"url": url, "json": json})
        wallet = json["user"]
        source = self.profiles[wallet]["live"]
        if json["type"] == "clearinghouseState":
            positions = []
            for item in source.get("positions") or []:
                positions.append({"position": {
                    "coin": item.get("coin"), "szi": str(item.get("size", "0")),
                    "positionValue": str(item.get("positionValue", "0")),
                    "entryPx": str(item.get("entryPx", item.get("markPx", "0"))),
                    "leverage": {"type": "cross", "value": item.get("leverage", 2)},
                }, "type": "oneWay"})
            return FakeResponse({"assetPositions": positions})
        if json["type"] == "userFills":
            if source.get("fills"):
                fills = source["fills"]
            else:
                metrics = self.profiles[wallet].get("profile", {}).get("metrics", {})
                last_fill = metrics.get("lastFillAt")
                fill_dt = (datetime.fromisoformat(str(last_fill).replace("Z", "+00:00"))
                           if last_fill else datetime.now(timezone.utc))
                fills = [{
                    "time": int(fill_dt.timestamp() * 1000),
                    "coin": "BTC", "dir": "Close Long", "closedPnl": "2",
                    "px": "60000", "sz": "0.01", "side": "A",
                }]
            return FakeResponse(fills)
        raise AssertionError("Unexpected Hyperliquid info request type")


class FakeExecutor:
    orders_enabled = True
    instrument_map = {
        "BTC": "BTC-PERPETUAL",
        "ETH": "ETH-PERPETUAL",
        "SOL": "SOL_USDC-PERPETUAL",
        "XRP": "XRP_USDC-PERPETUAL",
    }
    def __init__(self):
        self.positions = {}
        self.orders = []
        self.order_states = {}
        self.counter = 0
        self.amount_requests = []
    def amount_for_usd(self, coin, amount):
        self.amount_requests.append((coin, Decimal(str(amount))))
        return Decimal(str(amount))
    def get_position(self, instrument):
        return {"size": float(self.positions.get(instrument, Decimal("0")))}

    def get_positions(self, currency="BTC", kind="future"):
        return [{"size": str(size)} for size in self.positions.values() if Decimal(str(size)) != 0]

    def get_open_orders(self, currency="BTC", kind="future"):
        return list(getattr(self, "open_orders", []))
    def submit_order(self, *, instrument_name, side, amount, label, reduce_only=False):
        amount = Decimal(str(amount))
        old = self.positions.get(instrument_name, Decimal("0"))
        sign = Decimal("1") if side == "buy" else Decimal("-1")
        if reduce_only:
            new = old + sign * amount
            if old == 0 or (old > 0 and new < 0) or (old < 0 and new > 0):
                raise AssertionError("reduce-only order reversed the position")
        else:
            new = old + sign * amount
        self.positions[instrument_name] = new
        self.counter += 1
        order_id = "order-" + str(self.counter)
        self.orders.append({
            "instrument": instrument_name, "side": side, "amount": amount,
            "reduce_only": reduce_only, "label": label,
        })
        self.order_states[order_id] = {"order_state": "filled", "filled_amount": float(amount)}
        return {"order": {"order_id": order_id}}
    def get_order_state(self, order_id):
        return self.order_states[order_id]
    def cancel_order(self, order_id):
        return {"order_id": order_id}
    def close_position(self, instrument):
        amount = abs(self.positions.get(instrument, Decimal("0")))
        self.positions[instrument] = Decimal("0")
        self.counter += 1
        order_id = "close-" + str(self.counter)
        self.order_states[order_id] = {"order_state": "filled", "filled_amount": float(amount)}
        return {"order": {"order_id": order_id}}
    def get_user_trades_by_order(self, order_id):
        return []


def profile(wallet, positions=None, fills=None, now=None):
    now = now or datetime.now(timezone.utc)
    return {
        "address": wallet,
        "profile": {
            "displayName": "leader-" + wallet[-4:],
            "isActive": True,
            "metrics": {
                "score": 85,
                "profitFactor": 2.0,
                "maxDd30dPct": 8.0,
                "leverageUsual": 1.5,
                "lastFillAt": now.isoformat(),
            },
        },
        "live": {
            "degraded": False,
            "positions": positions or [],
            "fills": fills or [],
        },
    }


class HyperliquidMirrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = self.tmp.name + "/mirror.sqlite3"
        self.now = datetime.now(timezone.utc) + timedelta(seconds=2)
        self.executor = FakeExecutor()

    def tearDown(self):
        self.tmp.cleanup()

    def make_mirror(self, profiles, execute=False):
        return CopyTopHyperliquidMirror(
            self.db_path, session=FakeSession(profiles), executor=self.executor,
            execute_enabled=execute, now_fn=lambda: self.now,
            sleeper=lambda _: None,
        )

    @staticmethod
    def source_position(coin="BTC", size="0.01", value="1000", mark="60000", leverage=2, dex=""):
        return {
            "coin": coin, "dex": dex, "size": float(size),
            "positionValue": float(value), "markPx": float(mark),
            "entryPx": float(mark), "leverage": leverage,
        }

    def test_stale_lock_account_check_requires_no_positions_and_no_open_orders(self):
        mirror = self.make_mirror({WALLET_A: profile(WALLET_A)})
        self.assertTrue(mirror._deribit_account_flat_and_no_open_orders())
        self.executor.positions["BTC-PERPETUAL"] = Decimal("1")
        self.assertFalse(mirror._deribit_account_flat_and_no_open_orders())
        self.executor.positions.clear()
        self.executor.open_orders = [{"order_id": "pending"}]
        self.assertFalse(mirror._deribit_account_flat_and_no_open_orders())

    def test_inverse_copy_target_passes_usd_notional_directly_to_executor(self):
        mirror = self.make_mirror({WALLET_A: profile(WALLET_A)})
        source = {"value_usd": Decimal("1000"), "size": Decimal("0.01")}
        target = mirror._target_amount("BTC", source)
        self.assertEqual(target, Decimal("50"))
        self.assertEqual(self.executor.amount_requests, [("BTC", Decimal("50"))])

    def test_reads_leaderboard_then_official_hyperliquid_state_and_fills(self):
        session = FakeSession({WALLET_A: profile(WALLET_A)})
        mirror = CopyTopHyperliquidMirror(
            self.db_path, session=session, executor=self.executor,
            now_fn=lambda: self.now, sleeper=lambda _: None, api_request_interval=0,
        )
        result = mirror.cycle()
        self.assertEqual(result["status"], "BASELINE_RECORDED_NO_CHASE")
        self.assertEqual(result["selected_wallet"], WALLET_A)
        self.assertEqual(result["orders_submitted"], 0)
        self.assertEqual([x["json"]["type"] for x in session.post_calls],
                         ["clearinghouseState", "userFills"])
        self.assertTrue(all(x["url"] == "https://api.hyperliquid.xyz/info" for x in session.post_calls))
        self.assertEqual(session.calls, ["https://copy.top/v1/hyperliquid/traders"])
        self.assertEqual(result["leader_decisions"][0]["source"], "HYPERLIQUID_OFFICIAL_INFO")

    def test_official_position_normalization_preserves_size_entry_leverage_and_mark(self):
        session = FakeSession({WALLET_A: profile(WALLET_A, [
            self.source_position(coin="BTC", size="-0.02", value="1200", mark="60000", leverage=3)
        ])})
        mirror = CopyTopHyperliquidMirror(
            self.db_path, session=session, executor=self.executor,
            now_fn=lambda: self.now, sleeper=lambda _: None, api_request_interval=0,
        )
        data = mirror.official_trader_profile(WALLET_A, {"address": WALLET_A, "score": 90, "maxDd30dPct": 8})
        pos = data["live"]["positions"][0]
        self.assertEqual(pos["coin"], "BTC")
        self.assertEqual(Decimal(pos["size"]), Decimal("-0.02"))
        self.assertEqual(Decimal(pos["markPx"]), Decimal("60000"))
        self.assertEqual(pos["leverage"], 3)
        self.assertIn("lastFillAt", data["profile"]["metrics"])
        self.assertGreater(Decimal(data["profile"]["metrics"]["profitFactor"]), Decimal("0"))

    def test_official_api_failure_safe_holds_without_copytop_fallback(self):
        class FailingOfficialSession(FakeSession):
            def post(self, url, json=None, timeout=None, headers=None):
                self.post_calls.append({"url": url, "json": json})
                response = type("Response", (), {"status_code": 429, "text": "rate limited"})()
                error = requests.HTTPError("429 Client Error")
                error.response = response
                raise error
        session = FailingOfficialSession({WALLET_A: profile(WALLET_A)})
        mirror = CopyTopHyperliquidMirror(
            self.db_path, session=session, executor=self.executor,
            now_fn=lambda: self.now, sleeper=lambda _: None, api_request_interval=0,
        )
        result = mirror.cycle()
        self.assertEqual(result["status"], "SAFE_HOLD_ON_DATA_ERROR")
        self.assertEqual(result["orders_submitted"], 0)
        self.assertEqual(self.executor.orders, [])
        self.assertEqual(session.calls, ["https://copy.top/v1/hyperliquid/traders"])

    def test_first_snapshot_is_baseline_only_no_chase(self):
        p = profile(WALLET_A, [self.source_position()])
        mirror = self.make_mirror({WALLET_A: p}, execute=True)
        result = mirror.cycle()
        self.assertEqual(result["status"], "BASELINE_RECORDED_NO_CHASE")
        self.assertEqual(self.executor.orders, [])

    def test_new_source_position_opens_scaled_deribit_position(self):
        p = profile(WALLET_A)
        session = FakeSession({WALLET_A: p})
        mirror = CopyTopHyperliquidMirror(
            self.db_path, session=session, executor=self.executor,
            execute_enabled=True, now_fn=lambda: self.now, sleeper=lambda _: None,
        )
        mirror.cycle()  # empty baseline
        p["live"]["positions"] = [self.source_position(size="0.1", value="100", mark="1000")]
        result = mirror.cycle()
        self.assertEqual(result["status"], "MIRROR_CYCLE_COMPLETE")
        self.assertEqual(result["orders_submitted"], 1)
        self.assertEqual(self.executor.positions["BTC-PERPETUAL"], Decimal("25"))
        self.assertEqual(self.executor.orders[0]["side"], "buy")
        self.assertFalse(self.executor.orders[0]["reduce_only"])

    def test_lock_to_armed_transition_rebaselines_all_open_positions_without_chasing(self):
        p = profile(WALLET_A, [self.source_position(size="0.1", value="100", mark="1000")])
        session = FakeSession({WALLET_A: p})
        locked = CopyTopHyperliquidMirror(
            self.db_path, session=session, executor=self.executor,
            execute_enabled=False, now_fn=lambda: self.now, sleeper=lambda _: None,
        )
        first = locked.cycle()
        self.assertEqual(first["status"], "BASELINE_RECORDED_NO_CHASE")
        self.assertEqual(self.executor.orders, [])

        # A position is opened while the mirror is locked; it must become baseline.
        p["live"]["positions"] = [
            self.source_position(size="0.2", value="200", mark="1000"),
            self.source_position(coin="ETH", size="1", value="100", mark="100"),
        ]
        locked.cycle()
        self.assertEqual(self.executor.orders, [])

        armed = CopyTopHyperliquidMirror(
            self.db_path, session=session, executor=self.executor,
            execute_enabled=True, now_fn=lambda: self.now, sleeper=lambda _: None,
        )
        rearm = armed.cycle()
        self.assertEqual(rearm["status"], "MIRROR_ARMED_BASELINE_RECORDED_NO_CHASE")
        self.assertEqual(rearm["orders_submitted"], 0)
        self.assertEqual(self.executor.orders, [])
        self.assertEqual(armed._mirror_armed_wallet(), WALLET_A)
        with armed.db() as c:
            rows = {r["coin"]: dict(r) for r in c.execute(
                "SELECT coin,source_size,mirror_armed FROM hl_source_positions WHERE wallet=?",
                (WALLET_A,),
            )}
        self.assertEqual(rows["BTC"]["source_size"], "0.2")
        # SQLite baseline stores Decimal values using their canonical string form.
        self.assertEqual(rows["ETH"]["source_size"], "1.0")
        self.assertEqual(rows["BTC"]["mirror_armed"], 0)
        self.assertEqual(rows["ETH"]["mirror_armed"], 0)

        # Only a post-arm change is eligible for mirroring.
        p["live"]["positions"][0]["size"] = 0.3
        p["live"]["positions"][0]["positionValue"] = 300
        result = armed.cycle()
        self.assertEqual(result["status"], "MIRROR_CYCLE_COMPLETE")
        self.assertEqual(result["orders_submitted"], 1)
        self.assertEqual(len(self.executor.orders), 1)

    def test_partial_source_reduction_uses_reduce_only_delta(self):
        p = profile(WALLET_A)
        session = FakeSession({WALLET_A: p})
        mirror = CopyTopHyperliquidMirror(
            self.db_path, session=session, executor=self.executor,
            execute_enabled=True, now_fn=lambda: self.now, sleeper=lambda _: None,
        )
        mirror.cycle()
        p["live"]["positions"] = [self.source_position(size="0.1", value="100", mark="1000")]
        mirror.cycle()
        p["live"]["positions"] = [self.source_position(size="0.05", value="50", mark="1000")]
        result = mirror.cycle()
        self.assertEqual(result["status"], "MIRROR_CYCLE_COMPLETE")
        self.assertEqual(self.executor.positions["BTC-PERPETUAL"], Decimal("12.5"))
        self.assertTrue(self.executor.orders[-1]["reduce_only"])
        self.assertEqual(self.executor.orders[-1]["side"], "sell")

    def test_source_close_closes_deribit_position(self):
        p = profile(WALLET_A)
        session = FakeSession({WALLET_A: p})
        mirror = CopyTopHyperliquidMirror(
            self.db_path, session=session, executor=self.executor,
            execute_enabled=True, now_fn=lambda: self.now, sleeper=lambda _: None,
        )
        mirror.cycle()
        p["live"]["positions"] = [self.source_position(size="0.1", value="100", mark="1000")]
        mirror.cycle()
        p["live"]["positions"] = []
        result = mirror.cycle()
        self.assertEqual(result["status"], "MIRROR_CYCLE_COMPLETE")
        self.assertEqual(self.executor.positions["BTC-PERPETUAL"], Decimal("0"))
        self.assertEqual(result["position_changes"][0]["status"], "SYNCED")

    def test_fire_at_two_consecutive_losses_and_rotate_to_next_leader(self):
        stamp = int(self.now.timestamp() * 1000)
        losing_fills = [
            {"time": stamp - 1000, "coin": "BTC", "side": "A", "dir": "Close Long",
             "px": "100", "size": "1", "closedPnl": "-2"},
            {"time": stamp, "coin": "ETH", "side": "B", "dir": "Close Short",
             "px": "200", "size": "1", "closedPnl": "-1"},
        ]
        profiles = {
            WALLET_A: profile(WALLET_A, fills=losing_fills, now=self.now),
            WALLET_B: profile(WALLET_B, now=self.now),
        }
        mirror = self.make_mirror(profiles)
        result = mirror.cycle()
        self.assertEqual(result["selected_wallet"], WALLET_B)
        self.assertEqual(mirror._leader_state(WALLET_A)["status"], "FIRED")
        self.assertEqual(mirror._leader_state(WALLET_A)["loss_streak"], 2)

    def test_high_leverage_source_leader_up_to_25x_is_eligible(self):
        p = profile(WALLET_A, [self.source_position(leverage=20)])
        p["profile"]["metrics"]["leverageUsual"] = 20
        mirror = self.make_mirror({WALLET_A: p})
        result = mirror.cycle()
        self.assertEqual(result["status"], "BASELINE_RECORDED_NO_CHASE")
        self.assertEqual(result["selected_wallet"], WALLET_A)
        self.assertEqual(result["orders_submitted"], 0)

    def test_source_leverage_above_25x_is_rejected(self):
        p = profile(WALLET_A, [self.source_position(leverage=26)])
        p["profile"]["metrics"]["leverageUsual"] = 26
        mirror = self.make_mirror({WALLET_A: p})
        result = mirror.cycle()
        self.assertEqual(result["status"], "NO_ELIGIBLE_HYPERLIQUID_TRADER_EXIT")

    def test_hip3_positions_are_not_mapped_to_deribit(self):
        p = profile(WALLET_A, [self.source_position(coin="xyz:XYZ100", dex="xyz")])
        mirror = self.make_mirror({WALLET_A: p})
        result = mirror.cycle()
        self.assertEqual(result["source_positions"], 0)

    def test_execution_fails_closed_without_durable_turso_storage(self):
        with patch("copytop_hyperliquid_mirror.storage_backend", return_value="LOCAL_SQLITE"):
            mirror = CopyTopHyperliquidMirror(
                self.db_path, session=FakeSession({WALLET_A: profile(WALLET_A)}),
                executor=self.executor, execute_enabled=True,
                now_fn=lambda: self.now, sleeper=lambda _: None,
                require_durable_storage=True,
            )
        self.assertFalse(mirror.execute_enabled)
        self.assertEqual(mirror.execution_gate_error, "DURABLE_TURSO_STORAGE_REQUIRED")
        self.assertEqual(mirror.storage_backend, "LOCAL_SQLITE")

    def test_environment_flags_arm_testnet_copy_only_with_durable_storage(self):
        with patch.dict("os.environ", {
            "DERIBIT_TESTNET_COPY_ENABLED": "true",
            "DERIBIT_TESTNET_ORDERS_ENABLED": "true",
        }, clear=False), patch("copytop_hyperliquid_mirror.storage_backend", return_value="TURSO_CLOUD_SQLITE"):
            mirror = CopyTopHyperliquidMirror(
                self.db_path, session=FakeSession({WALLET_A: profile(WALLET_A)}),
                executor=FakeExecutor(), require_durable_storage=True,
                now_fn=lambda: self.now, sleeper=lambda _: None,
            )
        self.assertTrue(mirror.execute_enabled)
        self.assertTrue(mirror.executor.orders_enabled)
        self.assertEqual(mirror.execution_gate_error, "")
        self.assertEqual(mirror.max_position_usd, Decimal("50"))
        self.assertEqual(mirror.copy_multiplier, Decimal("0.25"))

    def test_app_does_not_override_environment_armed_copy_execution(self):
        from pathlib import Path
        source = (Path(__file__).resolve().parents[1] / "independent_radar" / "app.py").read_text(encoding="utf-8")
        self.assertNotIn("AUDIT_READ_ONLY_UNTIL_STAGE_9", source)
        self.assertNotIn("HYPERLIQUID_DERIBIT_MIRROR.execute_enabled=False", source)
        self.assertNotIn("HYPERLIQUID_DERIBIT_MIRROR.executor.orders_enabled=False", source)

    def test_execution_requires_explicit_order_gate(self):
        mirror = CopyTopHyperliquidMirror(
            self.db_path, session=FakeSession({WALLET_A: profile(WALLET_A)}),
            executor=type("LockedExecutor", (), {"orders_enabled": False})(),
            execute_enabled=True,
        )
        self.assertFalse(mirror.execute_enabled)
        self.assertEqual(mirror.execution_gate_error, "DERIBIT_TESTNET_ORDER_GATE_CLOSED")

    def test_ineligible_leader_closes_all_positions_reduce_only(self):
        p = profile(WALLET_A)
        mirror = self.make_mirror({WALLET_A: p}, execute=True)
        mirror.cycle()
        p["live"]["positions"] = [self.source_position(size="0.1", value="100", mark="1000")]
        mirror.cycle()
        self.assertEqual(self.executor.positions["BTC-PERPETUAL"], Decimal("25"))
        p["profile"]["metrics"]["score"] = 10
        result = mirror.cycle()
        self.assertEqual(result["status"], "NO_ELIGIBLE_HYPERLIQUID_TRADER_EXIT")
        self.assertEqual(self.executor.positions["BTC-PERPETUAL"], Decimal("0"))
        self.assertTrue(self.executor.orders[-1]["reduce_only"])

    def test_fired_leader_closes_after_processing_new_fills(self):
        p = profile(WALLET_A)
        mirror = self.make_mirror({WALLET_A: p}, execute=True)
        mirror.cycle()
        p["live"]["positions"] = [self.source_position(size="0.1", value="100", mark="1000")]
        mirror.cycle()
        stamp = int(self.now.timestamp() * 1000)
        p["live"]["fills"] = [
            {"time": stamp - 1000, "coin": "BTC", "side": "A", "dir": "Close Long", "px": "100", "size": "1", "closedPnl": "-2"},
            {"time": stamp, "coin": "ETH", "side": "B", "dir": "Close Short", "px": "200", "size": "1", "closedPnl": "-1"},
        ]
        result = mirror.cycle()
        self.assertEqual(mirror._leader_state(WALLET_A)["status"], "FIRED")
        self.assertEqual(self.executor.positions["BTC-PERPETUAL"], Decimal("0"))
        self.assertTrue(self.executor.orders[-1]["reduce_only"])
        self.assertEqual(result["status"], "NO_ELIGIBLE_HYPERLIQUID_TRADER_EXIT")

    def test_disappeared_leader_closes_registered_positions(self):
        p = profile(WALLET_A)
        session = FakeSession({WALLET_A: p})
        mirror = CopyTopHyperliquidMirror(self.db_path, session=session, executor=self.executor,
            execute_enabled=True, now_fn=lambda: self.now, sleeper=lambda _: None)
        mirror.cycle()
        p["live"]["positions"] = [self.source_position(size="0.1", value="100", mark="1000")]
        mirror.cycle()
        session.profiles.clear()
        result = mirror.cycle()
        self.assertEqual(result["status"], "NO_ELIGIBLE_HYPERLIQUID_TRADER_EXIT")
        self.assertEqual(self.executor.positions["BTC-PERPETUAL"], Decimal("0"))
        self.assertTrue(self.executor.orders[-1]["reduce_only"])

    def test_data_fetch_failure_holds_existing_position_without_orders_or_ledger_changes(self):
        p = profile(WALLET_A)
        session = FakeSession({WALLET_A: p})
        mirror = CopyTopHyperliquidMirror(
            self.db_path, session=session, executor=self.executor,
            execute_enabled=True, now_fn=lambda: self.now, sleeper=lambda _: None,
            api_request_interval=0,
        )
        mirror.cycle()  # initial baseline
        p["live"]["positions"] = [self.source_position(size="0.1", value="100", mark="1000")]
        opened = mirror.cycle()
        self.assertEqual(opened["status"], "MIRROR_CYCLE_COMPLETE")
        self.assertEqual(self.executor.positions["BTC-PERPETUAL"], Decimal("25"))

        before_orders = list(self.executor.orders)
        with mirror.db() as c:
            before_source = [tuple(r) for r in c.execute(
                "SELECT wallet,coin,source_size,source_value_usd,mirror_armed FROM hl_source_positions ORDER BY wallet,coin"
            )]
            before_mirrored = [tuple(r) for r in c.execute(
                "SELECT wallet,coin,instrument_name,side,target_amount FROM hl_deribit_positions ORDER BY wallet,coin"
            )]

        class BrokenLeaderSession(FakeSession):
            def get(self, url, params=None, timeout=None, headers=None):
                if url.endswith("/hyperliquid/traders/" + WALLET_A):
                    raise requests.ConnectionError("simulated Copy.top profile outage")
                return super().get(url, params=params, timeout=timeout, headers=headers)
            def post(self, url, json=None, timeout=None, headers=None):
                raise requests.ConnectionError("simulated Hyperliquid API outage")

        mirror.session = BrokenLeaderSession({WALLET_A: p})
        result = mirror.cycle()

        self.assertEqual(result["status"], "SAFE_HOLD_ON_DATA_ERROR")
        self.assertEqual(result["orders_submitted"], 0)
        self.assertEqual(self.executor.orders, before_orders)
        self.assertEqual(self.executor.positions["BTC-PERPETUAL"], Decimal("25"))
        with mirror.db() as c:
            after_source = [tuple(r) for r in c.execute(
                "SELECT wallet,coin,source_size,source_value_usd,mirror_armed FROM hl_source_positions ORDER BY wallet,coin"
            )]
            after_mirrored = [tuple(r) for r in c.execute(
                "SELECT wallet,coin,instrument_name,side,target_amount FROM hl_deribit_positions ORDER BY wallet,coin"
            )]
        self.assertEqual(after_source, before_source)
        self.assertEqual(after_mirrored, before_mirrored)

    def test_leaderboard_network_failure_returns_safe_hold_without_closing_position(self):
        p = profile(WALLET_A)
        mirror = self.make_mirror({WALLET_A: p}, execute=True)
        mirror.cycle()
        p["live"]["positions"] = [self.source_position(size="0.1", value="100", mark="1000")]
        mirror.cycle()
        before_orders = list(self.executor.orders)

        class BrokenLeaderboardSession(FakeSession):
            def get(self, url, params=None, timeout=None, headers=None):
                raise requests.ConnectionError("simulated leaderboard outage")

        mirror.session = BrokenLeaderboardSession({WALLET_A: p})
        result = mirror.cycle()
        self.assertEqual(result["status"], "SAFE_HOLD_ON_DATA_ERROR")
        self.assertEqual(result["orders_submitted"], 0)
        self.assertEqual(self.executor.orders, before_orders)
        self.assertEqual(self.executor.positions["BTC-PERPETUAL"], Decimal("25"))

    def test_existing_distributed_cycle_lease_blocks_overlap(self):
        mirror = self.make_mirror({WALLET_A: profile(WALLET_A)}, execute=True)
        with mirror.db() as conn:
            conn.execute("""INSERT INTO hl_mirror_meta(key,value)
                VALUES('stage2_copy_cycle_lock','other-worker')
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""")
        result = mirror.cycle()
        self.assertEqual(result["status"], "SAFE_HOLD")
        self.assertEqual(result["reason"], "COPYTOP_CYCLE_ALREADY_RUNNING")
        self.assertEqual(self.executor.orders, [])

    def test_external_one_shot_test_lock_holds_background_cycle(self):
        mirror = self.make_mirror({WALLET_A: profile(WALLET_A)}, execute=True)
        with mirror.db() as conn:
            conn.execute("""INSERT INTO hl_mirror_meta(key,value)
                VALUES('stage2_copy_test_lock','one-shot-owner')
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""")
        result = mirror.cycle()
        self.assertEqual(result["status"], "SAFE_HOLD")
        self.assertEqual(result["reason"], "COPYTOP_ONE_SHOT_TEST_LOCKED")
        self.assertEqual(self.executor.orders, [])

    def test_no_independent_stop_or_take_profit_is_configured(self):
        mirror = self.make_mirror({WALLET_A: profile(WALLET_A)})
        self.assertFalse(mirror.summary()["independent_sl_tp"])



    def test_last_fill_within_24_hours_is_eligible(self):
        p = profile(WALLET_A, now=self.now - timedelta(hours=23))
        result = self.make_mirror({WALLET_A: p}).cycle()
        self.assertEqual(result["status"], "BASELINE_RECORDED_NO_CHASE")
        self.assertEqual(result["selected_wallet"], WALLET_A)

    def test_last_fill_older_than_24_hours_is_rejected_with_reason(self):
        p = profile(WALLET_A, now=self.now - timedelta(hours=25))
        result = self.make_mirror({WALLET_A: p}).cycle()
        self.assertEqual(result["status"], "NO_ELIGIBLE_HYPERLIQUID_TRADER_EXIT")
        self.assertEqual(result["leader_decisions"][0]["decision"], "REJECTED_LAST_FILL_OUTSIDE_24H")

    def test_altcoin_positions_are_ignored_not_disqualifying(self):
        p = profile(WALLET_A, [
            self.source_position(coin="HYPE", size="2", value="200", mark="100", leverage=50),
            self.source_position(coin="SUI", size="10", value="100", mark="10", leverage=40),
            self.source_position(coin="BTC", size="0.01", value="600", mark="60000", leverage=2),
        ])
        mirror = self.make_mirror({WALLET_A: p})
        result = mirror.cycle()
        self.assertEqual(result["selected_wallet"], WALLET_A)
        self.assertEqual(result["source_positions"], 1)
        self.assertEqual(result["leader_decisions"][0]["decision"], "ELIGIBLE")
        self.assertIn("دلایل انتخاب / رد", mirror.dashboard_html())


if __name__ == "__main__":
    unittest.main()
