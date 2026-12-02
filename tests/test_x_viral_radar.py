import unittest
from independent_radar.x_viral_radar import detect_vip, extract_cashtags, liquidity_status, score_vip_post, select_unambiguous_token_match

class TestXVIPDetection(unittest.TestCase):
    def test_detects_elon_musk_from_direct_account_url(self):
        self.assertEqual(detect_vip("", "https://x.com/elonmusk/status/123456"), "Elon Musk")
    def test_does_not_attribute_mention_to_vip(self):
        self.assertIsNone(detect_vip("News Desk", "https://x.com/cryptonews/status/123456", ""))
    def test_detects_vitalik(self):
        self.assertEqual(detect_vip("", "https://nitter.net/vitalikbuterin/status/12"), "Vitalik Buterin")

class TestViralTokenMatching(unittest.TestCase):
    def test_extracts_cashtags_and_allowlisted_symbols(self):
        self.assertEqual(extract_cashtags("Big move for $PEPE and BTC, not just ethereum"), ["BTC", "PEPE"])
    def test_liquidity_trap_threshold(self):
        self.assertEqual(liquidity_status(1000, 500), "LIQUIDITY_TRAP_RISK")
    def test_liquid_pair_is_only_corroborated(self):
        self.assertEqual(liquidity_status(50000, 20000), "DEX_LIQUIDITY_CORROBORATED")
    def test_symbol_match_requires_one_contract(self):
        token = {"chain":"ethereum","contract":"0xabc","liquidity_usd":50000}
        self.assertEqual(select_unambiguous_token_match([token]), token)
    def test_ambiguous_symbol_is_not_mapped_to_largest_contract(self):
        tokens = [{"chain":"ethereum","contract":"0xabc","liquidity_usd":50000},{"chain":"base","contract":"0xdef","liquidity_usd":90000}]
        self.assertIsNone(select_unambiguous_token_match(tokens))
    def test_unverified_post_cannot_reach_high_priority(self):
        self.assertLess(score_vip_post(is_vip=True, crypto_relevant=True, age_minutes=5, has_cashtag=True, dex_liquidity_usd=0), 70)

if __name__ == "__main__": unittest.main()
