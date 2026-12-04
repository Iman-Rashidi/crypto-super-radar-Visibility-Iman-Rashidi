import json
import unittest
from decimal import Decimal
from deribit_testnet_executor import DeribitTestnetExecutor, TESTNET_WS_URL, ORDERS_ENABLED

class FakeWS:
    def __init__(self, response): self.response=response; self.sent=None
    def __enter__(self): return self
    def __exit__(self, *args): return False
    def send(self, value): self.sent=json.loads(value)
    def recv(self): return json.dumps(self.response)

class Tests(unittest.TestCase):
    def test_orders_are_explicitly_disabled(self):
        executor = DeribitTestnetExecutor(client_id="id", client_secret="secret")
        self.assertIs(ORDERS_ENABLED, False)
        self.assertIs(executor.orders_enabled, False)
        with self.assertRaisesRegex(RuntimeError, "ORDER_SUBMISSION_LOCKED"):
            executor.submit_order({"instrument_name": "BTC-PERPETUAL"})

    def test_rpc_preserves_deribit_error_code_and_bounded_message(self):
        class ErrorWS:
            def send(self, value): self.sent = json.loads(value)
            def recv(self, timeout=None):
                return json.dumps({"jsonrpc":"2.0","id":1,
                    "error":{"code":-32602,"message":"invalid amount: contract size mismatch"}})
            def close(self): pass
        e=DeribitTestnetExecutor(ws_connect=lambda url, **kwargs: ErrorWS(),
            client_id="id",client_secret="secret")
        with self.assertRaisesRegex(RuntimeError,
                r"DERIBIT_API_REJECTED_-32602:invalid amount: contract size mismatch"):
            e._rpc("public/test", {})

    def test_auth_uses_testnet_and_never_logs_secret(self):
        captured={}
        def connect(url, **kwargs):
            captured["url"]=url
            return FakeWS({"jsonrpc":"2.0","id":1,"result":{"access_token":"token-secret","expires_in":900,"scope":"account:read trade:read_write"}})
        e=DeribitTestnetExecutor(ws_connect=connect,client_id="id",client_secret="secret")
        result=e.authenticate()
        self.assertEqual(captured["url"],TESTNET_WS_URL)
        self.assertEqual(result["status"],"AUTHENTICATED_TESTNET")
        self.assertNotIn("secret",str(result))

    def test_unverified_fill_stays_pending(self):
        e=DeribitTestnetExecutor(client_id="id",client_secret="secret")
        self.assertEqual(e.prepare_order_preview({"status":"PENDING"})["status"],"PENDING_UNVERIFIED_RECEIPT")

    def test_explicit_mapping_and_caps(self):
        e=DeribitTestnetExecutor(client_id="id",client_secret="secret",instrument_map={"ethereum:0xabc":"BTC-PERPETUAL"})
        fill={"status":"VERIFIED","chain":"ethereum","tx_hash":"0x123","wallet":"0xwallet","token_address":"0xabc","side":"buy","quantity":"100","execution_price":"2"}
        out=e.prepare_order_preview(fill)
        self.assertEqual(out["status"],"PREVIEW_ONLY_NOT_SUBMITTED")
        self.assertEqual(out["copy_allocation_usd"],"50")
        self.assertFalse(out["order_submitted"])

    def test_no_mapping_fails_closed(self):
        e=DeribitTestnetExecutor(client_id="id",client_secret="secret")
        fill={"status":"VERIFIED","chain":"ethereum","tx_hash":"0x123","wallet":"0xwallet","token_address":"0xabc","side":"buy","quantity":"1","execution_price":"2"}
        self.assertEqual(e.prepare_order_preview(fill)["status"],"PENDING_NO_EXPLICIT_INSTRUMENT_MAPPING")


    def test_inverse_contract_amount_unit_is_usd(self):
        spec={"instrument_name":"BTC-PERPETUAL","kind":"future","state":"open","is_active":True,"instrument_type":"reversed","contract_size":10,"min_trade_amount":10,"tick_size":0.5}
        result=DeribitTestnetExecutor.validate_instrument_spec(spec)
        self.assertEqual(result["status"],"CONTRACT_METADATA_VALIDATED_NOT_ORDER_READY")
        self.assertEqual(result["amount_unit"],"USD")
        self.assertFalse(result["order_submission_enabled"])

    def test_linear_contract_amount_unit_is_base_currency(self):
        spec={"instrument_name":"BTC_USDC-PERPETUAL","kind":"future","state":"open","is_active":True,"instrument_type":"linear","contract_size":0.001,"min_trade_amount":0.001,"tick_size":0.5}
        result=DeribitTestnetExecutor.validate_instrument_spec(spec)
        self.assertEqual(result["amount_unit"],"base_currency")

    def test_closed_instrument_rejected(self):
        spec={"instrument_name":"BTC-PERPETUAL","kind":"future","state":"halted","is_active":True,"instrument_type":"reversed","contract_size":10,"min_trade_amount":10,"tick_size":0.5}
        self.assertEqual(DeribitTestnetExecutor.validate_instrument_spec(spec)["status"],"REJECTED_INSTRUMENT_NOT_OPEN")

    def test_incomplete_instrument_metadata_stays_pending(self):
        self.assertEqual(DeribitTestnetExecutor.validate_instrument_spec({"instrument_name":"BTC-PERPETUAL"})["status"],"PENDING_INCOMPLETE_CONTRACT_METADATA")

    def test_unsupported_instrument_depth_rejected(self):
        e=DeribitTestnetExecutor(client_id="id",client_secret="secret",instrument_map={"eth:0xabc":"BTC-PERPETUAL"})
        with self.assertRaisesRegex(ValueError,"unsupported order book depth"):
            e.order_book("BTC-PERPETUAL",depth=7)

    def test_explicit_testnet_order_gate_submits_only_market_order(self):
        class QueueWS:
            def __init__(self):
                self.responses = [
                    {"jsonrpc":"2.0","id":1,"result":{"access_token":"token","expires_in":900}},
                    {"jsonrpc":"2.0","id":2,"result":{"order":{"order_id":"test-order-1"}}},
                ]
                self.sent = []
            def send(self, value): self.sent.append(json.loads(value))
            def recv(self): return json.dumps(self.responses.pop(0))
            def close(self): pass

        ws = QueueWS()
        e = DeribitTestnetExecutor(
            ws_connect=lambda url, **kwargs: ws,
            client_id="id", client_secret="secret",
            instrument_map={"smoke-test":"BTC-PERPETUAL"},
            orders_enabled=True,
        )
        e.effective_leverage_snapshot = lambda instrument, amount: {
            "equity_usd": Decimal("1000"), "available_funds_usd": Decimal("1000"),
            "open_notional_usd": Decimal("0"), "proposed_order_notional_usd": Decimal("10"),
            "effective_leverage": Decimal("0.01"),
        }
        result = e.submit_order(
            instrument_name="BTC-PERPETUAL", side="buy",
            amount="10", label="csr-test-123",
        )
        self.assertEqual(result["order"]["order_id"], "test-order-1")
        self.assertEqual(ws.sent[1]["method"], "private/buy")
        self.assertEqual(ws.sent[1]["params"]["type"], "market")
        self.assertEqual(ws.sent[1]["params"]["amount"], 10.0)
        self.assertEqual(ws.sent[1]["params"]["instrument_name"], "BTC-PERPETUAL")


    def test_symbol_mapping_and_usd_contract_sizing(self):
        e = DeribitTestnetExecutor(
            client_id="id", client_secret="secret",
            instrument_map={
                "BTC":"BTC-PERPETUAL", "ETH":"ETH-PERPETUAL",
                "SOL":"SOL_USDC-PERPETUAL", "XRP":"XRP_USDC-PERPETUAL",
            },
        )
        specs = {
            "BTC-PERPETUAL":{"instrument_type":"reversed","contract_size":10,"min_trade_amount":10,"state":"open","is_active":True},
            "ETH-PERPETUAL":{"instrument_type":"reversed","contract_size":1,"min_trade_amount":1,"state":"open","is_active":True},
            "SOL_USDC-PERPETUAL":{"instrument_type":"linear","contract_size":0.001,"min_trade_amount":0.001,"state":"open","is_active":True},
            "XRP_USDC-PERPETUAL":{"instrument_type":"linear","contract_size":1,"min_trade_amount":1,"state":"open","is_active":True},
        }
        e.instrument_details = lambda instrument: specs[instrument]
        e.ticker = lambda instrument: {"mark_price":0.5 if instrument.startswith("XRP") else 100}
        self.assertEqual(e.amount_for_usd("BTC",50),Decimal("50"))
        self.assertEqual(e.amount_for_usd("ETH",50),Decimal("50"))
        self.assertEqual(e.amount_for_usd("SOL",50),Decimal("0.5"))
        self.assertEqual(e.amount_for_usd("XRP",50),Decimal("100"))


    def test_reduce_only_market_order_is_explicitly_flagged(self):
        class QueueWS:
            def __init__(self):
                self.responses = [
                    {"jsonrpc":"2.0","id":1,"result":{"access_token":"token","expires_in":900}},
                    {"jsonrpc":"2.0","id":2,"result":{"order":{"order_id":"reduce-order-1"}}},
                ]
                self.sent = []
            def send(self, value): self.sent.append(json.loads(value))
            def recv(self): return json.dumps(self.responses.pop(0))
            def close(self): pass

        ws = QueueWS()
        e = DeribitTestnetExecutor(
            ws_connect=lambda url, **kwargs: ws,
            client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"},
            orders_enabled=True,
        )
        e.order_notional_usd = lambda instrument, amount: Decimal("10")
        e.submit_order(
            instrument_name="BTC-PERPETUAL", side="sell",
            amount="10", label="hl-reduce-test", reduce_only=True,
        )
        self.assertTrue(ws.sent[1]["params"]["reduce_only"])

    def test_effective_leverage_cap_rejects_order_above_three_x(self):
        e = DeribitTestnetExecutor(client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"}, orders_enabled=True)
        e.effective_leverage_snapshot = lambda *args: {
            "equity_usd": Decimal("20"), "available_funds_usd": Decimal("100"),
            "open_notional_usd": Decimal("30"), "proposed_order_notional_usd": Decimal("40"),
            "effective_leverage": Decimal("3.5")}
        e._rpc = lambda *args, **kwargs: self.fail("entry RPC must not be called")
        with self.assertRaisesRegex(RuntimeError, "EFFECTIVE_LEVERAGE_LIMIT_EXCEEDED"):
            e.submit_order(instrument_name="BTC-PERPETUAL", side="buy", amount="100", label="cap-test")

    def test_order_notional_above_fifty_usd_is_rejected(self):
        e = DeribitTestnetExecutor(client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"}, orders_enabled=True, max_order_usd="50")
        e.effective_leverage_snapshot = lambda *args: {
            "equity_usd": Decimal("1000"), "available_funds_usd": Decimal("1000"),
            "open_notional_usd": Decimal("0"), "proposed_order_notional_usd": Decimal("50.01"),
            "effective_leverage": Decimal("0.051")}
        e._rpc = lambda *args, **kwargs: self.fail("over-cap entry RPC must not be called")
        with self.assertRaisesRegex(RuntimeError, "ORDER_USD_CAP_EXCEEDED"):
            e.submit_order(instrument_name="BTC-PERPETUAL", side="buy", amount="50.01", label="notional-cap-test")

    def test_missing_margin_data_blocks_entry(self):
        e = DeribitTestnetExecutor(client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"}, orders_enabled=True)
        e.effective_leverage_snapshot = lambda *args: (_ for _ in ()).throw(RuntimeError("DERIBIT_MARGIN_FIELDS_MISSING"))
        e._rpc = lambda *args, **kwargs: self.fail("entry RPC must not be called")
        with self.assertRaisesRegex(RuntimeError, "MARGIN_FIELDS_MISSING"):
            e.submit_order(instrument_name="BTC-PERPETUAL", side="buy", amount="10", label="margin-test")

    def test_reduce_only_exit_bypasses_entry_leverage_gate(self):
        e = DeribitTestnetExecutor(client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"}, orders_enabled=True)
        e.effective_leverage_snapshot = lambda *args: self.fail("reduce-only exit must bypass entry guard")
        e.order_notional_usd = lambda instrument, amount: Decimal("10")
        e._rpc = lambda method, params, authenticated=False: {"method": method, "params": params}
        result = e.submit_order(instrument_name="BTC-PERPETUAL", side="sell", amount="10",
                                label="reduce-only-exit", reduce_only=True)
        self.assertEqual(result["method"], "private/sell")
        self.assertTrue(result["params"]["reduce_only"])

    def test_account_leverage_snapshot_normalizes_inverse_and_linear_positions_to_usd(self):
        e = DeribitTestnetExecutor(client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"}, orders_enabled=True)
        equity = {"BTC": "0.01", "ETH": "0", "USDC": "100", "USDT": "0"}
        e.account_summaries = lambda: [
            {"currency": currency, "equity": value, "margin_balance": value,
             "available_funds": value, "initial_margin": "0", "cross_collateral_enabled": False}
            for currency, value in equity.items()]
        e._currency_usd_rate = lambda currency: {
            "BTC": Decimal("50000"), "ETH": Decimal("3000"),
            "USDC": Decimal("1"), "USDT": Decimal("1"),
        }[currency]
        e.get_positions = lambda currency, kind: (
            [{"instrument_name": "BTC-PERPETUAL", "size": "100", "mark_price": "50000"}]
            if currency == "BTC" and kind == "future" else
            [{"instrument_name": "SOL_USDC-PERPETUAL", "size": "2", "mark_price": "10",
              "settlement_currency": "USDC"}]
            if currency == "USDC" and kind == "future" else [])
        def rpc(method, params, authenticated=False):
            if method == "public/get_instrument":
                return {"instrument_type": "reversed" if params["instrument_name"] == "BTC-PERPETUAL" else "linear",
                        "settlement_currency": "USDC"}
            if method == "public/ticker":
                return {"mark_price": "50000"}
            raise AssertionError(method)
        e._rpc = rpc
        snapshot = e.effective_leverage_snapshot("BTC-PERPETUAL", "10")
        self.assertEqual(snapshot["equity_usd"], Decimal("600"))
        self.assertEqual(snapshot["open_notional_usd"], Decimal("120"))
        self.assertEqual(snapshot["proposed_order_notional_usd"], Decimal("10"))
        self.assertEqual(snapshot["effective_leverage"], Decimal("130") / Decimal("600"))

    def test_order_submission_locked(self):
        e=DeribitTestnetExecutor(client_id="id",client_secret="secret")
        with self.assertRaisesRegex(RuntimeError,"ORDER_SUBMISSION_LOCKED"):
            e.submit_order({})


    def test_zero_exposure_unsupported_currency_summary_is_ignored(self):
        e = DeribitTestnetExecutor(client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"})
        summaries = [
            {"currency":"EUR", "equity":"0", "margin_balance":"0",
             "available_funds":"0", "initial_margin":"0",
             "cross_collateral_enabled":False},
            {"currency":"BTC", "equity":"0.01", "margin_balance":"0.01",
             "available_funds":"0.01", "initial_margin":"0",
             "cross_collateral_enabled":False},
        ]
        e.account_summaries = lambda: summaries
        e._currency_usd_rate = lambda currency: Decimal("50000")
        e.get_positions = lambda currency, kind: []
        def rpc(method, params, authenticated=False):
            if method == "public/get_instrument":
                return {"instrument_type":"reversed", "settlement_currency":"BTC"}
            if method == "public/ticker":
                return {"mark_price":"50000"}
            raise AssertionError(method)
        e._rpc = rpc
        snapshot = e.effective_leverage_snapshot("BTC-PERPETUAL", "10")
        self.assertEqual(snapshot["equity_usd"], Decimal("500"))
        self.assertEqual(snapshot["margin_balance_usd"], Decimal("500"))

    def test_non_cross_margin_uses_only_contract_settlement_currency(self):
        e = DeribitTestnetExecutor(client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"})
        summaries = [
            {"currency":"BTC", "equity":"0.1", "margin_balance":"0.1",
             "available_funds":"0.1", "initial_margin":"0",
             "cross_collateral_enabled":False},
        ]
        for currency in ("BNB", "BUIDL", "EURR", "MATIC", "PAXG",
                         "SOL", "STETH", "USDE", "USYC", "XRP"):
            summaries.append({
                "currency":currency, "equity":"100", "margin_balance":"100",
                "available_funds":"100", "initial_margin":"0",
                "cross_collateral_enabled":False,
            })
        e.account_summaries = lambda: summaries
        e._currency_usd_rate = lambda currency: (
            Decimal("50000") if currency == "BTC"
            else self.fail(f"unrelated collateral currency was evaluated: {currency}")
        )
        e.get_positions = lambda currency, kind: []
        def rpc(method, params, authenticated=False):
            if method == "public/get_instrument":
                return {"instrument_type":"reversed", "settlement_currency":"BTC"}
            if method == "public/ticker":
                return {"mark_price":"50000"}
            raise AssertionError(method)
        e._rpc = rpc
        snapshot = e.effective_leverage_snapshot("BTC-PERPETUAL", "10")
        self.assertEqual(snapshot["equity_usd"], Decimal("5000"))
        self.assertEqual(snapshot["margin_balance_usd"], Decimal("5000"))
        self.assertEqual(snapshot["available_funds_usd"], Decimal("5000"))

    def test_non_cross_margin_requires_settlement_currency_summary(self):
        e = DeribitTestnetExecutor(client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"})
        e.account_summaries = lambda: [
            {"currency":"SOL", "equity":"100", "margin_balance":"100",
             "available_funds":"100", "initial_margin":"0",
             "cross_collateral_enabled":False}
        ]
        e._rpc = lambda method, params, authenticated=False: (
            {"instrument_type":"reversed", "settlement_currency":"BTC"}
            if method == "public/get_instrument" else self.fail(method)
        )
        with self.assertRaisesRegex(RuntimeError, "SETTLEMENT_MARGIN_SUMMARY_MISSING:BTC"):
            e.effective_leverage_snapshot("BTC-PERPETUAL", "10")

    def test_nonzero_unsupported_currency_exposure_blocks_entry(self):
        e = DeribitTestnetExecutor(client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"})
        e.account_summaries = lambda: [
            {"currency":"EUR", "equity":"1", "margin_balance":"1",
             "available_funds":"1", "initial_margin":"0",
             "cross_collateral_enabled":False}
        ]
        with self.assertRaisesRegex(RuntimeError, "DERIBIT_MARGIN_CURRENCY_UNSUPPORTED:EUR"):
            e.effective_leverage_snapshot("BTC-PERPETUAL", "10")

    def test_unsupported_currency_missing_margin_field_still_blocks(self):
        e = DeribitTestnetExecutor(client_id="id", client_secret="secret",
            instrument_map={"BTC":"BTC-PERPETUAL"})
        e.account_summaries = lambda: [
            {"currency":"EUR", "equity":"0", "margin_balance":"0",
             "available_funds":"0", "cross_collateral_enabled":False}
        ]
        with self.assertRaisesRegex(RuntimeError, "DERIBIT_MARGIN_FIELDS_MISSING"):
            e.effective_leverage_snapshot("BTC-PERPETUAL", "10")

if __name__ == "__main__": unittest.main()
