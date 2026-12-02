import unittest

from scripts.run_independent_radar_wallet_finder import aggregate_holder_accounts, overall_exit_code
from independent_radar.whale_behavior import (
    analyze_wallet_flows, build_decision, compare_snapshots, fetch_token_market, build_persian_report,
)


class WalletFinderAggregationTests(unittest.TestCase):
    def test_multiple_token_accounts_are_aggregated_to_one_owner_wallet(self):
        accounts = [
            {"address": "ATA_A", "owner": "WALLET_A", "uiAmount": 40.0},
            {"address": "ATA_B", "owner": "WALLET_A", "uiAmount": 35.0},
            {"address": "ATA_C", "owner": "WALLET_B", "uiAmount": 25.0},
        ]
        holders, valid_accounts = aggregate_holder_accounts(accounts, 100.0)
        self.assertEqual(len(holders), 2)
        self.assertEqual(holders[0]["wallet"], "WALLET_A")
        self.assertEqual(holders[0]["token_balance"], 75.0)
        self.assertEqual(holders[0]["token_accounts_count"], 2)
        self.assertEqual(holders[0]["supply_share_pct"], 75.0)
        self.assertEqual(holders[0]["classification"], "WHALE_CANDIDATE_UNVERIFIED")
        self.assertEqual(len(valid_accounts), 3)

    def test_whale_threshold_is_applied_to_aggregated_owner_share(self):
        accounts = [
            {"address": "ATA_A", "owner": "WALLET_A", "uiAmount": 0.3},
            {"address": "ATA_B", "owner": "WALLET_A", "uiAmount": 0.3},
            {"address": "ATA_C", "owner": "WALLET_B", "uiAmount": 0.4},
        ]
        holders, _ = aggregate_holder_accounts(accounts, 100.0)
        self.assertEqual(holders[0]["supply_share_pct"], 0.6)
        self.assertEqual(holders[0]["classification"], "WHALE_CANDIDATE_UNVERIFIED")
        self.assertEqual(holders[1]["classification"], "HOLDER_BELOW_WHALE_THRESHOLD")

    def test_missing_supply_does_not_fabricate_whale_classification(self):
        accounts = [{"address": "ATA_A", "owner": "WALLET_A", "uiAmount": 500.0}]
        holders, _ = aggregate_holder_accounts(accounts, None)
        self.assertEqual(holders[0]["supply_share_pct"], None)
        self.assertEqual(holders[0]["classification"], "LARGE_HOLDER_UNRANKED_SUPPLY_UNKNOWN")

    def test_zero_balance_and_unresolved_owner_are_not_counted(self):
        accounts = [
            {"address": "ATA_ZERO", "owner": "WALLET_ZERO", "uiAmount": 0.0},
            {"address": "ATA_UNKNOWN", "owner": None, "uiAmount": 100.0},
        ]
        holders, valid_accounts = aggregate_holder_accounts(accounts, 100.0)
        self.assertEqual(holders, [])
        self.assertEqual(valid_accounts, [])

    def test_workflow_fails_when_any_target_scan_failed(self):
        results = [
            {"status": "AVAILABLE"},
            {"status": "FAILED"},
            {"status": "PARTIAL"},
        ]
        self.assertEqual(overall_exit_code(results), 2)

    def test_workflow_succeeds_when_all_targets_have_reported_coverage(self):
        results = [{"status": "AVAILABLE"}, {"status": "PARTIAL"}]
        self.assertEqual(overall_exit_code(results), 0)

    def test_workflow_fails_when_no_results_exist(self):
        self.assertEqual(overall_exit_code([]), 2)

class WhaleBehaviourAnalysisTests(unittest.TestCase):
    def test_only_dex_swap_candidates_count_as_whale_buys_or_sells(self):
        target = {"whale_wallets": [{
            "wallet": "WALLET_A", "token_balance": 1000, "supply_share_pct": 10,
            "recent_events": [
                {"interpretation": "BUY_CANDIDATE_UNVERIFIED", "token_delta": 100,
                 "quote_asset_deltas": {"USDC": -25}, "direction": "INFLOW"},
                {"interpretation": "TRANSFER_OR_OTHER", "token_delta": 500,
                 "quote_asset_deltas": {}, "direction": "INFLOW"},
                {"interpretation": "SELL_CANDIDATE_UNVERIFIED", "token_delta": -20,
                 "quote_asset_deltas": {"USDT": 5}, "direction": "OUTFLOW"},
            ],
        }]}
        flows = analyze_wallet_flows(target, {"price_usd": 0.5})
        self.assertEqual(flows["totals"]["buy_candidate_events"], 1)
        self.assertEqual(flows["totals"]["sell_candidate_events"], 1)
        self.assertEqual(flows["totals"]["transfer_in_events"], 1)
        self.assertEqual(flows["classification"], "ACCUMULATION_CANDIDATE_UNVERIFIED")
        self.assertEqual(flows["wallets"][0]["current_value_usd_estimated"], 500)

    def test_transfer_only_activity_does_not_claim_accumulation(self):
        target = {"whale_wallets": [{
            "wallet": "WALLET_A", "token_balance": 1000, "supply_share_pct": 10,
            "recent_events": [{"interpretation": "TRANSFER_OR_OTHER",
                               "token_delta": 500, "direction": "INFLOW",
                               "quote_asset_deltas": {}}],
        }]}
        flows = analyze_wallet_flows(target, {"price_usd": 1})
        self.assertEqual(flows["classification"], "NO_VERIFIED_SWAP_EVIDENCE")
        self.assertEqual(flows["totals"]["buy_candidate_events"], 0)

    def test_decision_fails_closed_when_market_price_or_liquidity_missing(self):
        target = {"status": "AVAILABLE", "supply": 1000,
                  "top_wallets": [{"supply_share_pct": 60}]}
        decision = build_decision(target, {"status": "UNAVAILABLE"}, {}, {},
                                  {"status": "UNAVAILABLE"}, {"status": "UNAVAILABLE"})
        self.assertEqual(decision["signal"], "NO_SIGNAL_INSUFFICIENT_DATA")
        self.assertIsNone(decision["score_0_100"])

    def test_extreme_top_wallet_concentration_blocks_bullish_signal(self):
        target = {"status": "AVAILABLE", "supply": 1000,
                  "top_wallets": [{"supply_share_pct": 73}, {"supply_share_pct": 4}]}
        market = {"status": "AVAILABLE", "price_usd": 0.01,
                  "liquidity_usd": 100000, "fdv_usd": 1000000,
                  "volume_24h_usd": 20000, "buys_24h": 100, "sells_24h": 50}
        decision = build_decision(target, market, {"classification": "ACCUMULATION_CANDIDATE_UNVERIFIED"},
                                  {"1h": {"status": "AVAILABLE", "trend": "BULLISH"},
                                   "4h": {"status": "AVAILABLE", "trend": "BULLISH"}},
                                  {"status": "AVAILABLE", "value": 55},
                                  {"status": "NO_MATCHES"})
        self.assertEqual(decision["signal"], "EXTREME_CONCENTRATION_RISK")
        self.assertIn("تمرکز بسیار شدید", " ".join(decision["risk_flags"]))

    def test_previous_snapshot_comparison_reports_balance_change_not_trade_intent(self):
        current = {"snapshot_at": "2026-12-01T00:30:00Z", "targets": [{
            "symbol": "DER", "token_address": "MINT", "coverage": "FULL_PROGRAM_ACCOUNT_SCAN",
            "top_wallets": [{"wallet": "WALLET_A", "token_balance": 120, "supply_share_pct": 12}],
        }]}
        previous = {"snapshot_at": "2026-12-01T00:00:00Z", "targets": [{
            "symbol": "DER", "token_address": "MINT", "coverage": "FULL_PROGRAM_ACCOUNT_SCAN",
            "top_wallets": [{"wallet": "WALLET_A", "token_balance": 100, "supply_share_pct": 10}],
        }]}
        result = compare_snapshots(current, previous)
        self.assertEqual(result["compared_wallets"], 1)
        self.assertEqual(result["wallet_changes"][0]["balance_delta"], 20)
        self.assertIn("به‌تنهایی خرید یا فروش را ثابت نمی‌کند",
                      result["wallet_changes"][0]["note"])

    def test_gecko_terminal_failure_falls_back_to_dexscreener(self):
        class FakeResponse:
            def __init__(self, payload, status=200):
                self.payload, self.status = payload, status
                self.content = b"<rss/>"
            def raise_for_status(self):
                if self.status >= 400:
                    raise RuntimeError("HTTP")
            def json(self):
                return self.payload
        class FakeSession:
            def __init__(self):
                self.calls = 0
            def get(self, url, **kwargs):
                self.calls += 1
                if "geckoterminal" in url:
                    return FakeResponse({}, 503)
                return FakeResponse({"pairs": [{
                    "chainId": "solana", "pairAddress": "POOL_A", "dexId": "raydium",
                    "priceUsd": "0.025", "liquidity": {"usd": 50000},
                    "fdv": 500000, "marketCap": 400000, "volume": {"h24": 12000},
                    "txns": {"h24": {"buys": 60, "sells": 40}},
                    "priceChange": {"h24": 8.5},
                }]})
        result = fetch_token_market("MINT", session=FakeSession())
        self.assertEqual(result["source"], "DEXSCREENER")
        self.assertEqual(result["price_usd"], 0.025)
        self.assertEqual(result["liquidity_usd"], 50000)

    def test_native_sol_quote_is_valued_with_sol_price_and_motive_is_qualified(self):
        target = {"symbol": "DER", "token_address": "MINT", "status": "AVAILABLE",
                  "coverage": "FULL_PROGRAM_ACCOUNT_SCAN", "holders_discovered": 1,
                  "supply": 1000, "top_wallets": [{"supply_share_pct": 10}],
                  "whale_wallets": [{
                      "wallet": "WALLET_A", "token_balance": 100, "supply_share_pct": 10,
                      "recent_events": [{
                          "interpretation": "BUY_CANDIDATE_UNVERIFIED", "token_delta": 100,
                          "quote_asset_deltas": {"SOL": -2}, "direction": "INFLOW",
                      }],
                  }]}
        market = {"price_usd": 0.1, "price_change_24h_pct": -8,
                  "liquidity_usd": 50000, "fdv_usd": 500000,
                  "volume_24h_usd": 10000, "buys_24h": 30, "sells_24h": 20}
        flows = analyze_wallet_flows(
            target, market, sol_price_usd=50,
            sentiment={"value": 18},
            news={"items": [{"rule_based_tone": "NEGATIVE"}]},
            benchmarks={"BTC": {"change_24h_pct": -3}, "SOL": {"change_24h_pct": -6}},
        )
        self.assertEqual(flows["totals"]["quote_usd_known"], 100)
        self.assertEqual(flows["totals"]["buy_quote_usd_known"], 100)
        self.assertEqual(flows["totals"]["weighted_avg_buy_price_usd_estimated"], 1.0)
        self.assertEqual(flows["wallets"][0]["recent_buy_candidates"][0]["historical_execution_price_usd_estimated"], 1.0)
        self.assertEqual(flows["wallets"][0]["motive_confidence"], "LOW_UNVERIFIED")
        self.assertIn("خرید در افت", flows["wallets"][0]["motive_hypothesis"])
        self.assertTrue(any("BTC" in item for item in flows["wallets"][0]["motive_evidence"]))
        self.assertEqual(flows["wallets"][0]["motive_context"]["negative_news_count"], 1)
        decision = build_decision(target, market, flows, {}, {"status": "AVAILABLE"}, {"status": "NO_MATCHES"})
        report = build_persian_report(target, market, flows, {}, {"value": 20}, {"items": []},
                                      decision, {"status": "NO_COMPARABLE_WALLETS"})
        self.assertIn("فرضیه انگیزه کیف‌پول‌ها", report)
        self.assertIn("هیچ سفارش یا معامله‌ای انجام نمی‌شود", report)

    def test_snapshot_history_tracks_whale_set_entries_and_exits_only_on_full_scans(self):
        current = {"snapshot_at": "2026-12-01T01:00:00Z", "targets": [{
            "symbol": "DER", "token_address": "MINT", "coverage": "FULL_PROGRAM_ACCOUNT_SCAN",
            "whale_wallets": [{"wallet": "WALLET_A", "token_balance": 130, "supply_share_pct": 13},
                              {"wallet": "WALLET_C", "token_balance": 80, "supply_share_pct": 8}],
        }]}
        previous = {"snapshot_at": "2026-12-01T00:30:00Z", "targets": [{
            "symbol": "DER", "token_address": "MINT", "coverage": "FULL_PROGRAM_ACCOUNT_SCAN",
            "whale_wallets": [{"wallet": "WALLET_A", "token_balance": 100, "supply_share_pct": 10},
                              {"wallet": "WALLET_B", "token_balance": 90, "supply_share_pct": 9}],
        }]}
        result = compare_snapshots(current, previous)
        self.assertEqual(result["compared_wallets"], 3)
        rows = {x["wallet"]: x for x in result["wallet_changes"]}
        self.assertEqual(rows["WALLET_A"]["balance_delta"], 30)
        self.assertEqual(rows["WALLET_C"]["classification"], "NEW_IN_CURRENT_WHALE_SET_NOT_NEW_WALLET")
        self.assertEqual(rows["WALLET_B"]["classification"], "NOT_IN_CURRENT_WHALE_SET_NOT_PROOF_OF_SELL")

    def test_partial_snapshot_is_not_used_for_whale_history_comparison(self):
        current = {"snapshot_at": "2026-12-01T01:00:00Z", "targets": [{
            "symbol": "DER", "token_address": "MINT", "coverage": "PARTIAL_TOP20_TOKEN_ACCOUNTS_ONLY",
            "whale_wallets": [{"wallet": "WALLET_A", "token_balance": 130, "supply_share_pct": 13}],
        }]}
        previous = {"snapshot_at": "2026-12-01T00:30:00Z", "targets": [{
            "symbol": "DER", "token_address": "MINT", "coverage": "FULL_PROGRAM_ACCOUNT_SCAN",
            "whale_wallets": [{"wallet": "WALLET_A", "token_balance": 100, "supply_share_pct": 10}],
        }]}
        result = compare_snapshots(current, previous)
        self.assertEqual(result["status"], "NO_COMPARABLE_WALLETS")
        self.assertEqual(result["compared_wallets"], 0)
        self.assertEqual(result["skipped_targets"][0]["reason"], "PARTIAL_OR_UNMATCHED_HOLDER_COVERAGE")


if __name__ == "__main__":
    unittest.main()
