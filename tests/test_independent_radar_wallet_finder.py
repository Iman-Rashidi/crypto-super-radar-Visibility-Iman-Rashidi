import unittest

from scripts.run_independent_radar_wallet_finder import aggregate_holder_accounts, overall_exit_code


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


if __name__ == "__main__":
    unittest.main()
