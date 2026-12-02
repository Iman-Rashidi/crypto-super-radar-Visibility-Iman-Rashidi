import os
import tempfile
import unittest
from unittest.mock import patch
from independent_radar.engine import RadarEngine, score_pair
from independent_radar.news_radar import NewsRadar
from independent_radar.market_analyst import analyze_news, source_quality
from independent_radar.market_intelligence import analyze_candles, MarketIntelligence

class FakeResponse:
    def __init__(self,payload,content=b""): self.payload=payload; self.content=content
    def raise_for_status(self): return None
    def json(self): return self.payload

class FakeSession:
    def __init__(self,payload): self.payload=payload; self.calls=[]
    def get(self,url,**kwargs):
        self.calls.append(("GET",url)); return FakeResponse(self.payload)
    def post(self,url,**kwargs):
        self.calls.append(("POST",url)); return FakeResponse({"ok":True,"result":{"message_id":self.payload.get("result",{}).get("message_id",7)}})

class IndependentRadarTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=os.path.join(self.temp.name,"independent_radar.db")
    def tearDown(self): self.temp.cleanup()
    def pair(self,address="TokenAddress123456",liquidity=150000,volume=70000,change=12):
        return {"chainId":"solana","pairAddress":"PairAddress123",
            "url":"https://dexscreener.com/solana/PairAddress123",
            "baseToken":{"address":address,"name":"Radar Token","symbol":"RAD"},
            "priceUsd":"0.025","liquidity":{"usd":liquidity},"volume":{"h24":volume},
            "priceChange":{"h1":1.2,"h24":change},"fdv":2500000,
            "pairCreatedAt":1764000000000}

    def test_token_report_is_structured_persian_and_marks_unavailable_whales_and_security(self):
        engine=RadarEngine(self.db,session=FakeSession({}))
        row=engine._candidate(self.pair(), "TEST")
        telegram=engine.format_token_report_telegram(row)
        dashboard=engine.format_token_report_html(row)
        for label in ("شناسنامه و اعداد کلیدی","جریان نهنگ‌ها","پامپ/دامپ","روایت و احساسات بازار (داده مستقل موجود نیست)","راهنمای امن استفاده از کیف پول","NO_TRADE"):
            self.assertIn(label,telegram)
        self.assertIn("NOT VERIFIED",telegram)
        self.assertIn("آدرس معامله‌گر",telegram)
        self.assertIn("امنیت قرارداد ممیزی نشده",telegram)
        self.assertIn("token-report",dashboard)
        self.assertIn(row["token_address"],telegram)


    def test_pending_signal_price_snapshot_uses_exact_token_and_chain(self):
        pair=self.pair(address="TrackedToken123456")
        engine=RadarEngine(self.db,session=FakeSession({"pairs":[pair]}))
        row=engine.fetch_validation_snapshot("solana","TrackedToken123456")
        self.assertEqual(row["token_address"],"TrackedToken123456")
        self.assertEqual(row["chain_id"],"solana")
        self.assertEqual(row["price_usd"],0.025)
        self.assertEqual(row["source"],"SIGNAL_VALIDATION")
        self.assertIsNone(engine.fetch_validation_snapshot("ethereum","TrackedToken123456"))

    def test_base_quote_target_matching_and_quote_price_orientation(self):
        engine=RadarEngine(self.db,session=FakeSession({}))
        pair=self.pair(address="BASEContract123456")
        pair["priceUsd"]="2"; pair["priceNative"]="4"
        pair["quoteToken"]={"address":"TARGETQuote123456","name":"Target Quote","symbol":"TQ"}
        base=engine._candidate(pair,"TEST",target_address="BASEContract123456")
        quote=engine._candidate(pair,"TEST",target_address="targetquote123456")
        self.assertEqual(base["token_address"],"BASEContract123456")
        self.assertEqual(quote["token_address"],"TARGETQuote123456")
        self.assertEqual(quote["price_usd"],0.5)
        self.assertIsNone(engine._candidate(pair,"TEST",target_address="not-a-match"))

    def test_tiny_token_price_is_not_rounded_to_zero_in_dashboard_or_telegram(self):
        engine=RadarEngine(self.db,session=FakeSession({}))
        pair=self.pair()
        pair["priceUsd"]="0.00001532"
        pair["priceChange"]={"h1":-56.89,"h24":-42.10}
        row=engine._candidate(pair,"TEST")
        report=engine.build_token_report(row)
        telegram=engine.format_token_report_telegram(row)
        dashboard=engine.format_token_report_html(row)
        self.assertEqual(report["price"],"$0.00001532")
        self.assertIn("$0.00001532",telegram)
        self.assertIn("$0.00001532",dashboard)
        self.assertNotRegex(telegram, r"قیمت فعلی: \$0\.00(?:\s|$)")
        self.assertIn("-56.89%",telegram)
        self.assertIn("-42.10%",telegram)

    def test_placeholder_token_metadata_is_not_presented_as_a_real_name(self):
        engine=RadarEngine(self.db,session=FakeSession({}))
        pair=self.pair()
        pair["baseToken"]["name"]="coin + coin"
        pair["baseToken"]["symbol"]="coin"
        row=engine._candidate(pair,"TEST")
        report=engine.build_token_report(row)
        telegram=engine.format_token_report_telegram(row)
        self.assertIn("نام ثبت‌نشده",report["title"])
        self.assertNotIn("coin + coin",telegram)

    def test_report_marks_phase_unknown_and_has_no_fixed_invalidation(self):
        engine=RadarEngine(self.db,session=FakeSession({}))
        row=engine._candidate(self.pair(),"TEST")
        row["last_seen_at"]="2026-11-30T10:00:00+00:00"
        report=engine.build_token_report(row)
        self.assertIn("فاز موج نامشخص",report["phase"])
        self.assertNotIn("۱۸٪",report["invalidation"])
        self.assertIn("Swing Low",report["invalidation"])
        self.assertEqual(report["snapshot_at"],row["last_seen_at"])

    def test_report_uses_volume_liquidity_and_depth_instead_of_low_price(self):
        engine=RadarEngine(self.db,session=FakeSession({}))
        report=engine.build_token_report(engine._candidate(self.pair(liquidity=50000,volume=100000),"TEST"))
        self.assertFalse(any("۰٫۰۵" in item for item in report["strengths"]))
        self.assertEqual(report["volume_liquidity_ratio"],"2.00x")
        self.assertIn("50,000.00",report["pool_depth"])

    def test_telegram_failure_does_not_mark_alerted(self):
        class FailedSession:
            def post(self,*args,**kwargs): raise TimeoutError("network timeout")
        engine=RadarEngine(self.db,session=FailedSession())
        row=engine._candidate(self.pair(),"TEST"); engine._upsert(row)
        with patch.dict(os.environ,{"INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN":"test-token","INDEPENDENT_RADAR_TELEGRAM_CHAT_ID":"test-chat"}):
            result=engine._notify_if_due(row)
        self.assertEqual(result["status"],"FAILED")
        self.assertIsNone(engine.get_discoveries()[0]["alerted_at"])

    def test_telegram_message_is_capped_at_4096_utf16_units(self):
        class RecordingSession:
            def __init__(self): self.messages=[]
            def post(self,url,**kwargs):
                self.messages.append(kwargs["json"]["text"])
                return FakeResponse({"ok":True,"result":{"message_id":1}})
        session=RecordingSession(); engine=RadarEngine(self.db,session=session)
        row=engine._candidate(self.pair(),"TEST")
        with patch.object(engine,"format_token_report_telegram",return_value="😀"*5000), patch.dict(os.environ,{"INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN":"test-token","INDEPENDENT_RADAR_TELEGRAM_CHAT_ID":"test-chat"}):
            result=engine._notify_if_due(row)
        self.assertLessEqual(len(session.messages[0].encode("utf-16-le"))//2,4096)
        self.assertEqual(result["status"],"SENT")

    def test_scoring_detects_early_momentum_without_wallet_size_inference(self):
        pair=self.pair(liquidity=80000,volume=120000,change=20)
        pair["volume"]["h1"]=25000
        pair["priceChange"]["h1"]=5
        pair["txns"]={"h1":{"buys":90,"sells":35}}
        result=score_pair(pair)
        self.assertIn(result["status"],{"EARLY_SIGNAL","STRONG_SETUP"})
        self.assertEqual(result["score_components"]["transaction_count_bias"],0)
        self.assertIn("TRANSACTION_COUNTS_NOT_WHALE_EVIDENCE",result["risk_flags"])

    def test_solana_whale_samples_deduplicate_owners_and_transaction_signatures(self):
        class RPCIntelligence(MarketIntelligence):
            def _rpc(self, method, params):
                if method == "getAccountInfo":
                    return {"value":{"data":{"parsed":{"info":{"owner":"WalletOwner123"}}}}}
                if method == "getSignaturesForAddress":
                    return [{"signature":"SameSignature123"}]
                if method == "getTransaction":
                    return {"slot":12345,"blockTime":1796100000,"meta":{
                        "preTokenBalances":[{"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":100}}],
                        "postTokenBalances":[{"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":125}}],
                        "logMessages":["Program log: Instruction: Swap"]
                    }}
                raise AssertionError(method)
        intel=RPCIntelligence()
        wallets=intel._solana_wallet_activity("Mint123",[
            {"address":"TokenAccountA","uiAmount":60},
            {"address":"TokenAccountB","uiAmount":40},
        ])
        self.assertEqual(len(wallets),1)
        self.assertEqual(wallets[0]["wallet"],"WalletOwner123")
        self.assertEqual(wallets[0]["token_accounts_sampled"],2)
        self.assertEqual(wallets[0]["token_balance"],100)
        self.assertEqual(len(wallets[0]["recent_events"]),1)
        self.assertEqual(wallets[0]["net_sampled_token_delta"],25)
        self.assertEqual(wallets[0]["inflow_events"],1)
        self.assertEqual(wallets[0]["recent_events"][0]["interpretation"],"TRANSFER_OR_OTHER")
        self.assertEqual(wallets[0]["recent_events"][0]["quote_asset_deltas"],{})
        self.assertTrue(wallets[0]["recent_events"][0]["swap_log_hint_unverified"])
        self.assertEqual(wallets[0]["recent_events"][0]["block_time"],1796100000)
        self.assertEqual(intel._last_wallet_activity_audit["accounts_requested"],2)
        self.assertEqual(intel._last_wallet_activity_audit["owner_resolved_accounts"],2)
        self.assertEqual(intel._last_wallet_activity_audit["transactions_examined"],1)

    def test_solana_swap_candidate_requires_dex_program_and_opposing_stablecoin_delta(self):
        class RPCIntelligence(MarketIntelligence):
            def _rpc(self, method, params):
                if method == "getAccountInfo":
                    return {"value":{"data":{"parsed":{"info":{"owner":"WalletOwner123"}}}}}
                if method == "getSignaturesForAddress":
                    return [{"signature":"SwapSignature123"}]
                if method == "getTransaction":
                    return {"slot":12346,"blockTime":1796100100,"transaction":{"message":{"accountKeys":["TokenAccountA","USDCAccountA"],"instructions":[{"programId":"675kPX9MHTjS2zt1qfr1NYHuzejVb8F6QZ2Y7f3v","accounts":["TokenAccountA","USDCAccountA"]}]}},"meta":{
                        "preTokenBalances":[
                            {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":100}},
                            {"accountIndex":1,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":50}}
                        ],
                        "postTokenBalances":[
                            {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":125}},
                            {"accountIndex":1,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":40}}
                        ],"logMessages":[]}}
                raise AssertionError(method)
        wallets=RPCIntelligence()._solana_wallet_activity("Mint123",[{"address":"TokenAccountA","uiAmount":125}])
        event=wallets[0]["recent_events"][0]
        self.assertEqual(event["interpretation"],"BUY_CANDIDATE_UNVERIFIED")
        self.assertEqual(event["quote_asset_deltas"],{"USDC":-10})
        self.assertEqual(event["dex_programs_seen"],["RAYDIUM_AMM_V4"])



    def test_solana_owner_aggregate_delta_cannot_override_target_account_delta(self):
        class RPCIntelligence(MarketIntelligence):
            def _rpc(self, method, params):
                if method == "getAccountInfo": return {"value":{"data":{"parsed":{"info":{"owner":"WalletOwner123"}}}}}
                if method == "getSignaturesForAddress": return [{"signature":"SeparateOwnerAccountSignature"}]
                if method == "getTransaction":
                    return {"transaction":{"message":{"accountKeys":["TokenAccountA","TokenAccountB","USDCAccountA"],
                        "instructions":[{"programId":"675kPX9MHTjS2zt1qfr1NYHuzejVb8F6QZ2Y7f3v","accounts":["TokenAccountA","USDCAccountA"]}]}},
                        "meta":{"preTokenBalances":[
                            {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":100}},
                            {"accountIndex":1,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":0}},
                            {"accountIndex":2,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":50}}],
                            "postTokenBalances":[
                            {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":100}},
                            {"accountIndex":1,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":25}},
                            {"accountIndex":2,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":40}}]}}
                raise AssertionError(method)
        wallets=RPCIntelligence()._solana_wallet_activity("Mint123",[{"address":"TokenAccountA","uiAmount":100}])
        self.assertEqual(wallets[0]["recent_events"][0]["interpretation"],"TRANSFER_OR_OTHER")

    def test_solana_candidate_requires_quote_account_in_same_dex_instruction(self):
        class RPCIntelligence(MarketIntelligence):
            def _rpc(self, method, params):
                if method == "getAccountInfo": return {"value":{"data":{"parsed":{"info":{"owner":"WalletOwner123"}}}}}
                if method == "getSignaturesForAddress": return [{"signature":"SplitInstructionSignature"}]
                if method == "getTransaction":
                    return {"transaction":{"message":{"accountKeys":["TokenAccountA","USDCAccountA"],
                        "instructions":[{"programId":"675kPX9MHTjS2zt1qfr1NYHuzejVb8F6QZ2Y7f3v","accounts":["TokenAccountA"]}]}},
                        "meta":{"preTokenBalances":[
                            {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":100}},
                            {"accountIndex":1,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":50}}],
                            "postTokenBalances":[
                            {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":125}},
                            {"accountIndex":1,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":40}}]}}
                raise AssertionError(method)
        wallets=RPCIntelligence()._solana_wallet_activity("Mint123",[{"address":"TokenAccountA","uiAmount":125}])
        self.assertEqual(wallets[0]["recent_events"][0]["interpretation"],"TRANSFER_OR_OTHER")

    def test_solana_inner_dex_instruction_can_match_target_and_quote_accounts(self):
        class RPCIntelligence(MarketIntelligence):
            def _rpc(self, method, params):
                if method == "getAccountInfo": return {"value":{"data":{"parsed":{"info":{"owner":"WalletOwner123"}}}}}
                if method == "getSignaturesForAddress": return [{"signature":"InnerSwapSignature"}]
                if method == "getTransaction":
                    return {"slot":12347,"transaction":{"message":{"accountKeys":["TokenAccountA","USDCAccountA"],"instructions":[]}},
                        "meta":{"preTokenBalances":[
                            {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmountString":"100"}},
                            {"accountIndex":1,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"amount":"50000000","decimals":6}}],
                            "postTokenBalances":[
                            {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmountString":"125"}},
                            {"accountIndex":1,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"amount":"40000000","decimals":6}}],
                            "innerInstructions":[{"index":0,"instructions":[{"programId":"675kPX9MHTjS2zt1qfr1NYHuzejVb8F6QZ2Y7f3v","accounts":[0,1]}]}]}}
                raise AssertionError(method)
        wallets=RPCIntelligence()._solana_wallet_activity("Mint123",[{"address":"TokenAccountA","uiAmount":125}])
        self.assertEqual(wallets[0]["recent_events"][0]["interpretation"],"BUY_CANDIDATE_UNVERIFIED")
        self.assertEqual(wallets[0]["recent_events"][0]["quote_asset_deltas"],{"USDC":-10})

    def test_solana_dex_instruction_unrelated_to_target_account_is_not_swap_candidate(self):
        class RPCIntelligence(MarketIntelligence):
            def _rpc(self, method, params):
                if method == "getAccountInfo": return {"value":{"data":{"parsed":{"info":{"owner":"WalletOwner123"}}}}}
                if method == "getSignaturesForAddress": return [{"signature":"UnrelatedDexSignature123"}]
                if method == "getTransaction":
                    return {"transaction":{"message":{"instructions":[{
                        "programId":"675kPX9MHTjS2zt1qfr1NYHuzejVb8F6QZ2Y7f3v",
                        "accounts":["UnrelatedPoolAccount"]}]}},"meta":{
                        "preTokenBalances":[{"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":100}},
                            {"accountIndex":1,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":50}}],
                        "postTokenBalances":[{"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":125}},
                            {"accountIndex":1,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":40}}]}}
                raise AssertionError(method)
        wallets=RPCIntelligence()._solana_wallet_activity("Mint123",[{"address":"TokenAccountA","uiAmount":125}])
        self.assertEqual(wallets[0]["recent_events"][0]["interpretation"],"TRANSFER_OR_OTHER")
    def test_solana_transfer_with_stablecoin_delta_without_known_dex_program_is_not_swap_candidate(self):
        class RPCIntelligence(MarketIntelligence):
            def _rpc(self, method, params):
                if method == "getAccountInfo": return {"value":{"data":{"parsed":{"info":{"owner":"WalletOwner123"}}}}}
                if method == "getSignaturesForAddress": return [{"signature":"TransferSignature123"}]
                if method == "getTransaction": return {"meta":{"preTokenBalances":[{"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":100}},{"accountIndex":1,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":50}}],"postTokenBalances":[{"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":125}},{"accountIndex":1,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":40}}]},"transaction":{"message":{"instructions":[]}}}
                raise AssertionError(method)
        wallets=RPCIntelligence()._solana_wallet_activity("Mint123",[{"address":"TokenAccountA","uiAmount":125}])
        self.assertEqual(wallets[0]["recent_events"][0]["interpretation"],"TRANSFER_OR_OTHER")
    def test_whale_report_shows_sample_counts_but_keeps_not_verified_status(self):
        report={
            "asset":"TEST","chain":"solana","snapshot_at":"2026-12-01T04:00:00+00:00",
            "multi_timeframe_bias":"UNKNOWN","timeframe_coverage_pct":0,
            "technical":{},"derivatives":{"status":"UNAVAILABLE"},
            "holders":{"holder_count":None,"top10_account_concentration_pct":75.0,
                "sampled_unique_wallet_owners":2,"sampled_wallets_with_inflow":1,
                "sampled_wallets_with_outflow":1,"sampled_inflow_events":3,
                "sampled_outflow_events":2,"wallet_activity":[]},
            "whale":{"status":"UNKNOWN","note":"نمونه محدود است و خرید/فروش را اثبات نمی‌کند."},
            "market_psychology":{"status":"UNAVAILABLE"},"related_news":[],
        }
        message=MarketIntelligence.format_persian(report)
        self.assertIn("NOT VERIFIED",message)
        self.assertIn("نمونه مالکان یکتا: 2",message)
        self.assertIn("رویدادهای ورود/خروج: 3/2",message)
        self.assertIn("خرید/فروش را اثبات نمی‌کند",message)

    def test_whale_report_does_not_render_zero_owner_delta_as_outflow(self):
        report={
            "asset":"TEST","chain":"solana","snapshot_at":"2026-12-01T04:00:00+00:00",
            "multi_timeframe_bias":"UNKNOWN","timeframe_coverage_pct":0,
            "technical":{},"derivatives":{"status":"UNAVAILABLE"},
            "holders":{"holder_count":None,"top10_account_concentration_pct":75.0,
                "wallet_activity":[{"wallet":"WalletOwner123","token_balance":125,
                    "recent_events":[{"direction":"NO_NET_OWNER_DELTA","token_delta":0,
                        "sampled_account_token_delta":25,"matched_token_account":"TokenAccountA",
                        "interpretation":"BUY_CANDIDATE_UNVERIFIED",
                        "quote_asset_deltas":{"USDC":-10},
                        "dex_programs_seen":["RAYDIUM_AMM_V4"],
                        "block_time":1796100100,"signature":"SwapSignature123"}]}]},
            "whale":{"status":"UNKNOWN","note":"نامزد خرید اثبات نشده است."},
            "market_psychology":{"status":"UNAVAILABLE"},"related_news":[],
        }
        message=MarketIntelligence.format_persian(report)
        self.assertIn("بدون تغییر خالص در مجموع حساب‌های مالک",message)
        self.assertIn("تغییر خالص مالک: +0",message)
        self.assertIn("تغییر ATA نمونه: +25",message)
        self.assertIn("ATA تطبیق‌یافته: TokenAccountA",message)
        self.assertNotIn("خروج خالص در مجموع حساب‌های مالک",message)

    def test_whale_event_report_exposes_quote_dex_and_timestamp_evidence(self):
        report={
            "asset":"TEST","chain":"solana","snapshot_at":"2026-12-01T04:00:00+00:00",
            "multi_timeframe_bias":"UNKNOWN","timeframe_coverage_pct":0,
            "technical":{},"derivatives":{"status":"UNAVAILABLE"},
            "holders":{"holder_count":None,"top10_account_concentration_pct":75.0,
                "sampled_unique_wallet_owners":1,"sampled_wallets_with_inflow":1,
                "sampled_wallets_with_outflow":0,"sampled_inflow_events":1,
                "sampled_outflow_events":0,"wallet_activity":[{
                    "wallet":"WalletOwner123","token_balance":125,
                    "recent_events":[{"direction":"INFLOW","token_delta":25,
                        "sampled_account_token_delta":25,
                        "interpretation":"BUY_CANDIDATE_UNVERIFIED",
                        "quote_asset_deltas":{"USDC":-10},
                        "dex_programs_seen":["RAYDIUM_AMM_V4"],
                        "block_time":1796100100,"signature":"SwapSignature123"}]}]},
            "whale":{"status":"UNKNOWN","note":"نامزد خرید اثبات نشده است."},
            "market_psychology":{"status":"UNAVAILABLE"},"related_news":[],
        }
        message=MarketIntelligence.format_persian(report)
        self.assertIn("BUY_CANDIDATE_UNVERIFIED",message)
        self.assertIn("USDC: -10",message)
        self.assertIn("RAYDIUM_AMM_V4",message)
        self.assertIn("2026-",message)
        self.assertIn("NOT VERIFIED",message)
    def test_missing_whale_sample_counts_are_not_rendered_as_zero(self):
        report={
            "asset":"TEST","chain":"solana","snapshot_at":"2026-12-01T04:00:00+00:00",
            "multi_timeframe_bias":"UNKNOWN","timeframe_coverage_pct":0,
            "technical":{},"derivatives":{"status":"UNAVAILABLE"},
            "holders":{"holder_count":None,"top10_account_concentration_pct":None},
            "whale":{"status":"UNKNOWN","note":"اطلاعات نمونه‌برداری موجود نیست."},
            "market_psychology":{"status":"UNAVAILABLE"},"related_news":[],
        }
        message=MarketIntelligence.format_persian(report)
        self.assertIn("نمونه مالکان یکتا: ناموجود",message)
        self.assertNotIn("نمونه مالکان یکتا: 0",message)
    def test_scoring_flags_possible_dump_on_sharp_hourly_reversal(self):
        pair=self.pair(liquidity=100000,volume=200000,change=120)
        pair["priceChange"]["h1"]=-18
        result=score_pair(pair)
        self.assertEqual(result["status"],"POSSIBLE_DUMP")
        self.assertIn("NEGATIVE_1H_REVERSAL",result["risk_flags"])

    def test_scoring_flags_low_liquidity(self):
        result=score_pair(self.pair(liquidity=1000,volume=300))
        self.assertEqual(result["status"],"HIGH_RISK")
        self.assertIn("LOW_LIQUIDITY",result["risk_flags"])
    def test_manual_search_persists_to_separate_sqlite_and_watchlist(self):
        session=FakeSession({"pairs":[self.pair()]})
        engine=RadarEngine(self.db,session=session)
        rows=engine.search("RAD")
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["source"],"MANUAL_SEARCH")
        engine.add_watchlist("solana","TokenAddress123456")
        watch=engine.get_watchlist()
        self.assertEqual(len(watch),1)
        self.assertEqual(watch[0]["token_symbol"],"RAD")
        self.assertEqual(engine.get_discoveries()[0]["token_address"],"TokenAddress123456")
    def test_market_snapshot_uses_public_market_endpoint(self):
        session=FakeSession({"bitcoin":{"usd":90000,"usd_24h_change":1.5}})
        engine=RadarEngine(self.db,session=session)
        result=engine.market_snapshot()
        self.assertIn("bitcoin",result)
        self.assertTrue(session.calls[0][1].startswith("https://api.coingecko.com/"))
    def test_manual_search_rejects_empty_query(self):
        engine=RadarEngine(self.db,session=FakeSession({"pairs":[]}))
        with self.assertRaises(ValueError): engine.search(" ")
    def test_light_dashboard_and_aircraft_radar_branding(self):
        from pathlib import Path
        source = (Path(__file__).resolve().parents[1] / "independent_radar" / "app.py").read_text(encoding="utf-8")
        self.assertIn("#f8fafc", source)
        self.assertIn("#e2e8f0", source)
        self.assertIn("INDEPENDENT RADAR", source)
        self.assertIn("aircraft radar", source)
        self.assertIn("gr.Timer(600)", source)
        self.assertIn("جست‌وجوی رادار", source)

    def test_telegram_test_sends_one_explicit_test_message(self):
        session=FakeSession({"ok":True,"result":{"message_id":123}})
        engine=RadarEngine(self.db,session=session)
        with patch.dict(os.environ, {
            "INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN":"test-token",
            "INDEPENDENT_RADAR_TELEGRAM_CHAT_ID":"test-chat",
        }):
            result=engine.telegram_test()
        self.assertEqual(result["status"],"SENT")
        self.assertEqual(result["message_id"],123)
        self.assertEqual(len(session.calls),1)
        self.assertEqual(session.calls[0][0],"POST")
        self.assertIn("/sendMessage",session.calls[0][1])

    def test_telegram_test_does_not_call_api_without_secrets(self):
        session=FakeSession({"ok":True,"result":{"message_id":123}})
        engine=RadarEngine(self.db,session=session)
        with patch.dict(os.environ, {}, clear=True):
            result=engine.telegram_test()
        self.assertEqual(result["status"],"NOT_CONFIGURED")
        self.assertEqual(session.calls,[])

    def test_dashboard_exposes_explicit_telegram_test_control(self):
        from pathlib import Path
        source=(Path(__file__).resolve().parents[1]/"independent_radar"/"app.py").read_text(encoding="utf-8")
        self.assertIn("تست پیام تلگرام",source)
        self.assertIn("do_telegram_test",source)
        self.assertIn("ارسال نمونه هشدار فارسی",source)
        self.assertIn("اسکن خبر و ارسال فارسی",source)

    def test_news_sample_sends_explicit_farsi_demo_message(self):
        session=FakeSession({"ok":True,"result":{"message_id":88}})
        news=NewsRadar(self.db,session=session)
        with patch.dict(os.environ, {
            "INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN":"test-token",
            "INDEPENDENT_RADAR_TELEGRAM_CHAT_ID":"test-chat",
        }):
            result=news.send_sample()
        self.assertEqual(result["status"],"SENT")
        self.assertEqual(result["message_id"],88)
        self.assertEqual(len(session.calls),1)
        self.assertIn("/sendMessage",session.calls[0][1])

    def test_news_sample_does_not_send_without_secrets(self):
        session=FakeSession({"ok":True,"result":{"message_id":88}})
        news=NewsRadar(self.db,session=session)
        with patch.dict(os.environ, {}, clear=True):
            result=news.send_sample()
        self.assertEqual(result["status"],"NOT_CONFIGURED")
        self.assertEqual(session.calls,[])

    def test_news_fetch_uses_english_google_feed_and_parses_fallback_rss(self):
        rss = b"""<?xml version="1.0"?><rss version="2.0"><channel>
        <item><title>Crypto token launch announcement</title>
        <link>https://example-news.test/story/1</link><guid>story-1</guid>
        <pubDate>Mon, 30 Nov 2026 10:00:00 GMT</pubDate>
        <description>New token launch details</description></item>
        </channel></rss>"""
        class RSSSession:
            def __init__(self): self.calls=[]
            def get(self,url,**kwargs):
                self.calls.append((url,kwargs))
                return FakeResponse({},rss)
        session=RSSSession()
        news=NewsRadar(self.db,session=session)
        items=news.fetch()
        self.assertGreaterEqual(len(items),1)
        self.assertTrue(all(item["guid"]=="story-1" for item in items))
        google_calls=[call for call in session.calls if "news.google.com" in call[0]]
        self.assertTrue(google_calls)
        self.assertEqual(google_calls[0][1]["params"]["hl"],"en-US")
        self.assertEqual(google_calls[0][1]["params"]["ceid"],"DE:en")
        self.assertGreaterEqual(news.last_fetch_diagnostics["fallback_feeds_ok"],1)
        self.assertEqual(news.last_fetch_diagnostics["freshness_window_hours"],24)
        self.assertEqual(news.last_fetch_diagnostics["fallback_feeds_total"],12)

    def test_news_parser_supports_atom_feeds_and_iso_dates(self):
        atom = b"""<?xml version="1.0" encoding="utf-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry><title>Ethereum protocol update</title>
          <id>https://blog.ethereum.org/posts/update-1</id>
          <link href="https://blog.ethereum.org/posts/update-1"/>
          <updated>2026-11-30T10:00:00Z</updated>
          <summary>Protocol development update</summary></entry>
        </feed>"""
        news=NewsRadar(self.db,session=FakeSession({}))
        items=news._parse_feed(atom,"Ethereum Foundation")
        self.assertEqual(len(items),1)
        item=next(iter(items.values()))
        self.assertEqual(item["source_tier"],"OFFICIAL_SOURCE")
        self.assertTrue(NewsRadar._published_is_fresh(item["published_at"]))

    def test_news_fetch_reports_source_errors_instead_of_silent_zero(self):
        class BrokenSession:
            def get(self,url,**kwargs):
                raise TimeoutError("feed timeout")
        news=NewsRadar(self.db,session=BrokenSession())
        self.assertEqual(news.fetch(),[])
        self.assertTrue(news.last_fetch_diagnostics["errors"])
        self.assertEqual(news.last_fetch_diagnostics["unique_fresh_items"],0)

    def test_market_analyst_detects_hawkish_fed_risk_off_event(self):
        result = analyze_news("Federal Reserve signals higher interest rates for longer", source_domain="federalreserve.gov")
        self.assertEqual(result["event_type"], "MONETARY_POLICY")
        self.assertEqual(result["direction"], "RISK_OFF")
        self.assertIn("BTC", result["affected_assets"])
        self.assertGreaterEqual(result["confidence_score"], 75)

    def test_market_analyst_detects_inflation_and_etf_flows(self):
        inflation = analyze_news("US CPI inflation hotter than expected", source_domain="bls.gov")
        self.assertEqual(inflation["event_type"], "INFLATION")
        self.assertEqual(inflation["direction"], "RISK_OFF")
        etf = analyze_news("Spot Bitcoin ETF records strong inflows", source_domain="coindesk.com")
        self.assertEqual(etf["event_type"], "ETF_FLOWS")
        self.assertEqual(etf["direction"], "POSITIVE")
        self.assertIn("BTC", etf["affected_assets"])

    def test_market_analyst_filters_non_market_crypto_crime_story(self):
        result = analyze_news("RUSI warns governments about crypto crime and sanctions evaders", source_domain="decrypt.co")
        self.assertEqual(result["event_type"], "GENERAL")
        self.assertEqual(result["priority"], "LOW")
        self.assertEqual(result["affected_assets"], [])

    def test_source_quality_distinguishes_official_from_media(self):
        self.assertGreater(source_quality("sec.gov"), source_quality("decrypt.co"))
        self.assertGreater(source_quality("decrypt.co"), source_quality("unknown.example"))

    def test_source_quality_counts_only_distinct_additional_domains(self):
        self.assertEqual(source_quality("reuters.com",["reuters.com"]),72)
        self.assertEqual(source_quality("reuters.com",["reuters.com","bloomberg.com"]),78)


    def test_news_clean_strips_html_markup(self):
        from independent_radar.news_radar import _clean
        self.assertEqual(_clean("<p>Market <b>shock</b></p>"), "Market shock")

    def test_news_filters_educational_basics_articles(self):
        self.assertTrue(NewsRadar._is_low_value_content("DeFi Basics", "DeFi 101 explains decentralized finance"))
        self.assertFalse(NewsRadar._is_low_value_content("SEC approves spot Bitcoin ETF"))

    def test_news_ticker_extraction_identifies_bitcoin_and_explicit_ticker(self):
        tickers = NewsRadar._extract_tickers("Coinbase CEO discusses Bitcoin and $WLFI")
        self.assertIn("BTC", tickers)
        self.assertIn("WLFI", tickers)

    def test_news_translation_accepts_persian_unicode_output(self):
        class TranslationSession:
            def get(self,url,**kwargs):
                return FakeResponse([[["بیت‌کوین و بازار رمزارز","Bitcoin and crypto market",None,None]]])
        news=NewsRadar(self.db,session=TranslationSession())
        self.assertIn("بیت‌کوین",news._translate("Bitcoin and crypto market"))


    def test_news_category_marks_dump_risk(self):
        self.assertEqual(NewsRadar._category("Crypto liquidity drain and rug pull"),"RISK")

    def test_news_category_marks_influencer_token_topics(self):
        self.assertEqual(NewsRadar._category("Elon Musk and new token launch"),"INFLUENCER_OR_TOKEN")

    def test_default_database_filename_is_independent_radar_db(self):
        from unittest.mock import patch
        with patch.dict(os.environ, {"INDEPENDENT_RADAR_DATA_DIR": self.temp.name}, clear=True):
            engine = RadarEngine(session=FakeSession({"pairs": []}))
        self.assertEqual(os.path.basename(engine.db_path), "independent_radar.db")
        self.assertTrue(os.path.isfile(engine.db_path))

    def test_host_app_mounts_two_sibling_tabs_and_keeps_old_dashboard(self):
        from pathlib import Path
        host = (Path(__file__).resolve().parents[1] / "app.py").read_text(encoding="utf-8")
        self.assertIn('with gr.Tabs():', host)
        self.assertIn('with gr.Tab("📊 داشبورد نظارتی · Turso"):', host)
        self.assertIn(".gradio-container [role=tablist]", host)
        self.assertIn(".csr .card *{color:#f8fafc!important}", host)
        self.assertIn('build_app()', host)
        self.assertIn('from crypto_super_radar.database import connect_database', host)
        radar = (Path(__file__).resolve().parents[1] / "independent_radar" / "app.py").read_text(encoding="utf-8")
        self.assertIn('with gr.Tab("📡 Independent Radar · رادار مستقل"):', radar)
        self.assertIn('independent_radar.db', (Path(__file__).resolve().parents[1] / "independent_radar" / "engine.py").read_text(encoding="utf-8"))

    def test_background_scan_runs_research_alert_scans(self):
        import independent_radar.app as radar_app

        class StopLoop(Exception):
            pass

        with patch.object(radar_app, "ENGINE") as engine, patch.object(
            radar_app.time, "sleep", side_effect=StopLoop
        ):
            with self.assertRaises(StopLoop):
                radar_app._background_scan_loop()

        engine.scan_latest.assert_called_once_with(send_alerts=True)
        engine.news.scan_and_notify.assert_called_once_with(send_alerts=True)
        engine.scan_latest.return_value = {"alerts": []}

    def test_no_render_database_or_exchange_dependencies(self):
        import inspect
        import independent_radar.engine as module
        source=inspect.getsource(module)
        self.assertNotIn("BloFin",source)
        self.assertNotIn("Bybit",source)
        self.assertNotIn("connect_database",source)
        self.assertIn('TRADE_AUTHORIZATION = "NO_TRADE"',source)

    def test_news_rejects_missing_publication_timestamp(self):
        self.assertFalse(NewsRadar._published_is_fresh(None))
        self.assertFalse(NewsRadar._published_is_fresh("not-a-date"))

    def test_news_token_hunt_uses_quote_token_contract_when_quote_matches(self):
        pair=self.pair(address="BASEContract123456")
        pair["baseToken"]={"address":"BASEContract123456","name":"Base Asset","symbol":"BASE"}
        pair["quoteToken"]={"address":"WLFIContract123456","name":"World Liberty","symbol":"WLFI"}
        pair["liquidity"]={"usd":25000}
        pair["volume"]={"h24":40000}
        session=FakeSession({"pairs":[pair]})
        news=NewsRadar(self.db,session=session)
        found=news._hunt_news_tokens(["WLFI"])
        self.assertEqual(len(found),1)
        self.assertEqual(found[0]["contract"],"WLFIContract123456")
        self.assertEqual(found[0]["name"],"World Liberty")
        self.assertEqual(found[0]["matched_side"],"quote")
        self.assertEqual(news.last_token_hunt_diagnostics["matched_pairs"],1)

    def test_market_analyst_maps_named_public_equity_issuer(self):
        result=analyze_news("Nvidia quarterly results beat expectations",source_domain="reuters.com")
        self.assertEqual(result["event_type"],"EARNINGS")
        self.assertEqual(result["direction"],"POSITIVE")
        self.assertIn("NVDA",result["affected_assets"])
        cashtag=analyze_news("TSLA reports quarterly earnings miss",source_domain="reuters.com")
        self.assertIn("TSLA",cashtag["affected_assets"])
        self.assertEqual(cashtag["direction"],"NEGATIVE")

    def test_news_alert_is_persian_and_persists_event_deduplication(self):
        from unittest.mock import patch
        class ControlledNews(NewsRadar):
            def __init__(self,*args,**kwargs):
                super().__init__(*args,**kwargs)
                self.items=[]
            def fetch(self):
                self.last_fetch_diagnostics={"errors":[],"google_news_queries_ok":10,
                    "google_news_queries_total":10,"fallback_feeds_ok":12,
                    "fallback_feeds_total":12,"freshness_window_hours":24}
                return list(self.items)
            def _translate(self,text):
                return {"Spot Bitcoin ETF records strong inflows":"ورود سرمایه به صندوق قابل معامله بیت‌کوین",
                    "Institutional demand increased":"تقاضای نهادی افزایش یافت"}.get(text,"ترجمه فارسی")
            def _hunt_news_tokens(self,tickers):
                self.last_token_hunt_diagnostics={"queries":0,"matched_pairs":0,"errors":[]}
                return []
        class RecordingSession(FakeSession):
            def __init__(self,payload):
                super().__init__(payload)
                self.messages=[]
            def post(self,url,**kwargs):
                self.messages.append(kwargs.get("json",{}).get("text",""))
                return super().post(url,**kwargs)
        session=RecordingSession({"ok":True,"result":{"message_id":77}})
        news=ControlledNews(self.db,session=session)
        common={"url":"https://www.coindesk.com/news/etf-flow",
            "source":"CoinDesk","source_domain":"coindesk.com","source_tier":"TRUSTED_MEDIA",
            "published_at":"Mon, 30 Nov 2026 10:00:00 GMT","category":"MARKET_NEWS",
            "description":"Institutional demand increased","corroborating_sources":{"coindesk.com"}}
        with patch.dict(os.environ,{"INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN":"test-token",
            "INDEPENDENT_RADAR_TELEGRAM_CHAT_ID":"test-chat"}):
            news.items=[dict(common,guid="event-one",title="Spot Bitcoin ETF records strong inflows")]
            first=news.scan_and_notify(send_alerts=True)
            self.assertEqual(first["sent"],1)
            message=session.messages[-1]
            self.assertIn("اولویت:",message)
            self.assertIn("مثبت",message)
            self.assertIn("تحلیل:",message)
            self.assertNotIn("POSITIVE",message)
            self.assertNotIn("HIGH",message)
            second_title="Strong inflows records Bitcoin ETF Spot"
            news.items=[dict(common,guid="event-two",title=second_title)]
            second=news.scan_and_notify(send_alerts=True)
        self.assertEqual(second["sent"],0)
        self.assertEqual(len([call for call in session.calls if call[0]=="POST"]),1)

    def test_background_scan_reports_failures_instead_of_silencing_them(self):
        from pathlib import Path
        source=(Path(__file__).resolve().parents[1]/"independent_radar"/"app.py").read_text(encoding="utf-8")
        self.assertIn("_LOGGER.exception",source)
        self.assertIn("_LAST_SCAN_STATUS",source)


    def test_multi_timeframe_candle_analysis_returns_indicators_and_trend(self):
        candles=[]
        for i in range(80):
            close=100+i*0.8
            candles.append({"open":close-0.2,"high":close+1,"low":close-1,
                "close":close,"volume":1000+(i%5)*100})
        result=analyze_candles(candles)
        self.assertEqual(result["status"],"AVAILABLE")
        self.assertEqual(result["trend"],"BULLISH")
        self.assertIsNotNone(result["rsi14"])
        self.assertIsNotNone(result["ema20"])
        self.assertIsNotNone(result["atr14"])

    def test_multi_factor_report_does_not_invent_holder_or_whale_data(self):
        intelligence=MarketIntelligence(session=FakeSession({}))
        report=intelligence.analyze(row={"chain_id":"solana","token_address":"Mint123",
            "token_symbol":"TEST","pair_address":""})
        self.assertEqual(report["trade_authorization"],"NO_TRADE")
        self.assertIsNone(report["holders"]["holder_count"])
        self.assertEqual(report["whale"]["status"],"UNKNOWN")
        message=intelligence.format_persian(report)
        self.assertIn("تعداد هولدرها: در منبع فعلی موجود نیست",message)
        self.assertIn("ردیابی نهنگ‌ها تأیید نشده است",message)
        self.assertIn("NO_TRADE",message)

    def test_multi_factor_dashboard_has_on_demand_analysis_controls(self):
        from pathlib import Path
        source=(Path(__file__).resolve().parents[1]/"independent_radar"/"app.py").read_text(encoding="utf-8")
        self.assertIn("تحلیل چندعاملی + ارسال تلگرام",source)
        self.assertIn("do_market_intelligence",source)
        self.assertIn("related_news",source)


    def test_dex_symbol_does_not_borrow_unrelated_cex_derivatives(self):
        intelligence=MarketIntelligence(session=FakeSession({}))
        with (
            patch.object(intelligence,"_technical",return_value=({},[])),
            patch.object(intelligence,"_solana_holders",return_value={"status":"PARTIAL"}),
            patch.object(intelligence,"_fear_greed",return_value={"status":"UNAVAILABLE"}),
            patch.object(intelligence,"_derivatives",side_effect=AssertionError("wrong CEX mapping")),
        ):
            report=intelligence.analyze(row={"chain_id":"solana","token_address":"mint",
                "token_symbol":"SOL","pair_address":"dex-pool"},symbol="SOL")
        self.assertEqual(report["derivatives"]["status"],"NOT_APPLICABLE")

    def test_market_intelligence_report_includes_related_asset_news(self):
        report={"asset":"BTC","chain":"CEX","snapshot_at":"2026-11-30T00:00:00Z",
            "multi_timeframe_bias":"BULLISH","technical":{},
            "derivatives":{"status":"NOT_APPLICABLE"},
            "holders":{"status":"UNAVAILABLE","holder_count":None},
            "whale":{"status":"UNAVAILABLE","note":"wallet data unavailable"},
            "market_psychology":{"status":"AVAILABLE","value":35,"classification":"Fear"},
            "related_news":[{"title_fa":"ورود سرمایه به ETF بیت‌کوین","priority":"HIGH",
                "published_at":"2026-11-30T00:00:00Z"}],
            "trade_authorization":"NO_TRADE"}
        message=MarketIntelligence.format_persian(report)
        self.assertIn("اخبار مرتبط با دارایی",message)
        self.assertIn("ورود سرمایه به ETF بیت‌کوین",message)
        self.assertIn("Fear",message)


    def test_solana_account_swap_is_not_dropped_when_owner_net_delta_is_zero(self):
        class RPCIntelligence(MarketIntelligence):
            def _rpc(self, method, params):
                if method == "getAccountInfo":
                    return {"value":{"data":{"parsed":{"info":{"owner":"WalletOwner123"}}}}}
                if method == "getSignaturesForAddress":
                    return [{"signature":"OffsettingAtaSwapSignature"}]
                if method == "getTransaction":
                    return {"transaction":{"message":{"accountKeys":["TokenAccountA","TokenAccountB","USDCAccountA"],
                        "instructions":[{"programId":"675kPX9MHTjS2zt1qfr1NYHuzejVb8F6QZ2Y7f3v",
                            "accounts":["TokenAccountA","USDCAccountA"]}]}},
                        "meta":{"preTokenBalances":[
                            {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":100}},
                            {"accountIndex":1,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":25}},
                            {"accountIndex":2,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":50}}],
                            "postTokenBalances":[
                            {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":125}},
                            {"accountIndex":1,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":0}},
                            {"accountIndex":2,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":40}}]}}
                raise AssertionError(method)
        wallets=RPCIntelligence()._solana_wallet_activity("Mint123",[{"address":"TokenAccountA","uiAmount":125}])
        self.assertEqual(len(wallets[0]["recent_events"]),1)
        event=wallets[0]["recent_events"][0]
        self.assertEqual(event["token_delta"],0)
        self.assertEqual(event["sampled_account_token_delta"],25)
        self.assertEqual(event["direction"],"NO_NET_OWNER_DELTA")
        self.assertEqual(event["interpretation"],"BUY_CANDIDATE_UNVERIFIED")


    def test_shared_signature_is_evaluated_for_every_sampled_owner_ata(self):
        class RPCIntelligence(MarketIntelligence):
            def __init__(self):
                super().__init__()
                self.transaction_fetches = 0

            def _rpc(self, method, params):
                if method == "getAccountInfo":
                    return {"value":{"data":{"parsed":{"info":{"owner":"WalletOwner123"}}}}}
                if method == "getSignaturesForAddress":
                    return [{"signature":"SharedAtaSignature123"}]
                if method == "getTransaction":
                    self.transaction_fetches += 1
                    return {
                        "slot": 12348,
                        "transaction":{"message":{
                            "accountKeys":["TokenAccountA","TokenAccountB","USDCAccountA"],
                            "instructions":[{
                                "programId":"675kPX9MHTjS2zt1qfr1NYHuzejVb8F6QZ2Y7f3v",
                                "accounts":["TokenAccountB","USDCAccountA"]
                            }]
                        }},
                        "meta":{
                            "preTokenBalances":[
                                {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":10}},
                                {"accountIndex":1,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":0}},
                                {"accountIndex":2,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":50}}
                            ],
                            "postTokenBalances":[
                                {"accountIndex":0,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":10}},
                                {"accountIndex":1,"mint":"Mint123","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":5}},
                                {"accountIndex":2,"mint":"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v","owner":"WalletOwner123","uiTokenAmount":{"uiAmount":49}}
                            ]
                        }
                    }
                raise AssertionError(method)

        intelligence = RPCIntelligence()
        wallets = intelligence._solana_wallet_activity("Mint123", [
            {"address":"TokenAccountA","uiAmount":10},
            {"address":"TokenAccountB","uiAmount":5},
        ])
        self.assertEqual(len(wallets), 1)
        self.assertEqual(len(wallets[0]["recent_events"]), 1)
        event = wallets[0]["recent_events"][0]
        self.assertEqual(event["interpretation"], "BUY_CANDIDATE_UNVERIFIED")
        self.assertEqual(event["matched_token_account"], "TokenAccountB")
        self.assertEqual(len(event["sampled_account_deltas"]), 2)
        self.assertEqual(intelligence.transaction_fetches, 1)
        self.assertEqual(intelligence._last_wallet_activity_audit["transactions_examined"], 1)

    def test_native_sol_lamport_delta_is_not_treated_as_swap_quote_evidence(self):
        class RPCIntelligence(MarketIntelligence):
            def _rpc(self, method, params):
                if method == "getAccountInfo":
                    return {"value":{"data":{"parsed":{"info":{"owner":"WalletOwner123"}}}}}
                if method == "getSignaturesForAddress":
                    return [{"signature":"NativeSolDiagnosticOnly"}]
                if method == "getTransaction":
                    return {
                        "slot": 12349,
                        "blockTime": 1796100000,
                        "transaction":{"message":{
                            "accountKeys":["WalletOwner123","TokenAccountA"],
                            "instructions":[{
                                "programId":"675kPX9MHTjS2zt1qfr1NYHuzejVb8F6QZ2Y7f3v",
                                "accounts":["WalletOwner123","TokenAccountA"]
                            }]
                        }},
                        "meta":{
                            "preBalances":[2_000_000_000, 2_000_000],
                            "postBalances":[1_800_000_000, 2_000_000],
                            "fee":5000,
                            "preTokenBalances":[{
                                "accountIndex":1,"mint":"Mint123","owner":"WalletOwner123",
                                "uiTokenAmount":{"uiAmount":10}
                            }],
                            "postTokenBalances":[{
                                "accountIndex":1,"mint":"Mint123","owner":"WalletOwner123",
                                "uiTokenAmount":{"uiAmount":15}
                            }]
                        }
                    }
                raise AssertionError(method)
        wallets = RPCIntelligence()._solana_wallet_activity(
            "Mint123", [{"address":"TokenAccountA","uiAmount":15}]
        )
        event = wallets[0]["recent_events"][0]
        self.assertEqual(event["interpretation"], "TRANSFER_OR_OTHER")
        self.assertEqual(event["quote_asset_deltas"], {})
        self.assertAlmostEqual(event["native_sol_net_delta_diagnostic"], -0.199995)

if __name__=="__main__": unittest.main()
