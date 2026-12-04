import os
import tempfile
import unittest

from bybit_demo_executor import BybitDemoExecutor, DEMO_BASE_URL


class Response:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


class Session:
    def __init__(self):
        self.gets = []
        self.posts = []
        self.position_result = {"list": []}
        self.order_status = "Filled"
        self.execution_rows = [{"orderId": "demo-order", "execQty": "0.5"}]

    def get(self, url, params=None, headers=None, timeout=None):
        self.gets.append((url, params or {}))
        if url.endswith("instruments-info"):
            return Response({"retCode": 0, "result": {"list": [{
                "symbol": "BTCUSDT",
                "status": "Trading",
                "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001"},
                "priceFilter": {"tickSize": "0.1"},
            }]}})
        if url.endswith("wallet-balance"):
            return Response({"retCode": 0, "result": {"list": [{"totalAvailableBalance": "500"}]}})
        if url.endswith("position/list"):
            return Response({"retCode": 0, "result": self.position_result})
        if url.endswith("order/realtime"):
            return Response({"retCode": 0, "result": {"list": [{
                "orderId": "demo-order",
                "orderStatus": self.order_status,
                "cumExecQty": "0.5",
                "avgPrice": "100",
            }]}})
        if url.endswith("execution/list"):
            return Response({"retCode": 0, "result": {"list": self.execution_rows}})
        raise AssertionError("Unexpected GET endpoint: " + url)

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append((url, json))
        return Response({"retCode": 0, "result": {"orderId": "demo-order"}})


class BybitDemoExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.session = Session()
        self.executor = BybitDemoExecutor(
            session=self.session,
            db_path=os.path.join(self.tmp.name, "orders.db"),
            api_key="test-key",
            api_secret="test-secret",
            symbol_map={"ethereum:0xtoken": "BTCUSDT"},
        )
        self.fill = {
            "status": "VERIFIED",
            "chain": "ethereum",
            "tx_hash": "0x" + "a" * 64,
            "wallet": "0x" + "1" * 40,
            "token_address": "0xtoken",
            "side": "buy",
            "quantity": "2",
            "execution_price": "100",
            "wallet_status": "ACTIVE",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_live_url_rejected(self):
        with self.assertRaises(ValueError):
            BybitDemoExecutor(
                base_url="https://api.bybit.com",
                db_path=os.path.join(self.tmp.name, "live.db"),
            )

    def test_unverified_receipt_never_contacts_exchange(self):
        self.fill["status"] = "PENDING"
        result = self.executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "PENDING_UNVERIFIED_RECEIPT")
        self.assertFalse(self.session.gets)
        self.assertFalse(self.session.posts)

    def test_buy_is_filled_and_verified_with_execution_evidence(self):
        result = self.executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "FILLED_DEMO")
        self.assertEqual(result["executed_qty"], "0.5")
        order = self.session.posts[0][1]
        self.assertNotIn("reduceOnly", order)
        self.assertEqual(order["stopLoss"], "85.0")
        self.assertEqual(order["takeProfit"], "145.0")
        self.assertLessEqual(float(result["allocation_usdt"]), 50)
        self.assertTrue(all(url.startswith(DEMO_BASE_URL) for url, _ in self.session.gets))

    def test_sell_is_reduce_only_and_clamped_to_existing_long(self):
        self.fill["side"] = "sell"
        self.session.position_result = {"list": [{
            "symbol": "BTCUSDT", "side": "Buy", "size": "0.1",
        }]}
        self.session.execution_rows = [{"orderId": "demo-order", "execQty": "0.1"}]
        result = self.executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "FILLED_DEMO")
        self.assertEqual(result["qty"], "0.1")
        self.assertTrue(result["reduce_only"])
        order = self.session.posts[0][1]
        self.assertTrue(order["reduceOnly"])
        self.assertNotIn("stopLoss", order)
        self.assertNotIn("takeProfit", order)

    def test_sell_without_existing_long_never_submits_order(self):
        self.fill["side"] = "sell"
        result = self.executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "SKIPPED_NO_LONG_TO_REDUCE")
        self.assertFalse(self.session.posts)

    def test_buy_with_existing_position_is_rejected_to_prevent_flip_or_accumulation(self):
        self.session.position_result = {"list": [{
            "symbol": "BTCUSDT", "side": "Sell", "size": "0.1",
        }]}
        result = self.executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "SKIPPED_EXISTING_POSITION")
        self.assertFalse(self.session.posts)

    def test_duplicate_order_blocked_after_executor_restart(self):
        self.executor.execute_verified_fill(self.fill)
        restarted = BybitDemoExecutor(
            session=self.session,
            db_path=os.path.join(self.tmp.name, "orders.db"),
            api_key="test-key",
            api_secret="test-secret",
            symbol_map={"ethereum:0xtoken": "BTCUSDT"},
        )
        result = restarted.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "DUPLICATE_IGNORED")
        self.assertEqual(len(self.session.posts), 1)

    def test_missing_mapping_skipped(self):
        self.fill["token_address"] = "0x" + "b" * 40
        result = self.executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "SKIPPED_NOT_LISTED")
        self.assertFalse(self.session.posts)

    def test_fired_wallet_blocked(self):
        self.fill["wallet_status"] = "FIRED"
        result = self.executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "SKIPPED_TRADER_FIRED")
        self.assertFalse(self.session.gets)

    def test_missing_secrets_do_not_claim_order(self):
        executor = BybitDemoExecutor(
            session=self.session,
            db_path=os.path.join(self.tmp.name, "no-secrets.db"),
            api_key="",
            api_secret="",
            symbol_map={"ethereum:0xtoken": "BTCUSDT"},
        )
        result = executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "SKIPPED_CREDENTIALS_MISSING")

    def test_pending_order_is_not_reported_as_filled(self):
        self.session.order_status = "New"
        result = self.executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "ORDER_ACCEPTED_PENDING_FILL")
        self.assertNotIn("FILLED", result["status"])

    def test_partial_fill_is_reported_as_partial(self):
        self.session.order_status = "PartiallyFilled"
        result = self.executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "PARTIALLY_FILLED_DEMO")
        self.assertEqual(result["executed_qty"], "0.5")

    def test_missing_execution_evidence_is_not_reported_as_filled(self):
        self.session.execution_rows = []
        result = self.executor.execute_verified_fill(self.fill)
        self.assertEqual(result["status"], "FILL_EVIDENCE_MISSING_NO_RETRY")


if __name__ == "__main__":
    unittest.main()
