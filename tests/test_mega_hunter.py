import sys, unittest
from crypto_super_radar.mega_hunter import Candidate, score, hard_rejects, snapshot_record, PaperPosition, paper_basket_step

def good(**kw):
    base = dict(chain="base", contract="0xabc", symbol="TEST", price_usd=0.005,
                market_cap_usd=20_000_000, fdv_usd=30_000_000, liquidity_usd=400_000,
                volume_24h_usd=2_000_000, holders=20_000, top10_holder_pct=30,
                sell_tax_pct=1, honeypot=False, mint_active=False, freeze_active=False,
                safety_proven=True, team_known=True, unlock_30d_pct_supply=1,
                product_score=16, whale_accumulation=0.8, chart_score=8, catalyst_score=7)
    base.update(kw); return Candidate(**base)

class MegaHunterTests(unittest.TestCase):
    def test_good_candidate_serious(self):
        r = score(good()); self.assertGreater(r["score"], 75)
        self.assertEqual(r["verdict"], "SERIOUS_CANDIDATE"); self.assertTrue(r["telegram_worthy"])
    def test_honeypot_hard_reject_despite_score(self):
        r = score(good(honeypot=True)); self.assertEqual(r["verdict"], "REJECT")
        self.assertIn("HONEYPOT", r["hard_rejects"])
    def test_sell_tax_and_mint_reject(self):
        self.assertIn("SELL_TAX_OVER_5PCT", hard_rejects(good(sell_tax_pct=9)))
        self.assertIn("MINT_ACTIVE", hard_rejects(good(mint_active=True)))
    def test_safety_unproven_fail_closed(self):
        self.assertIn("SAFETY_UNPROVEN_FAIL_CLOSED", hard_rejects(good(safety_proven=False)))
    def test_price_not_sub_cent_reject(self):
        self.assertIn("PRICE_NOT_SUB_CENT", hard_rejects(good(price_usd=0.02)))
    def test_thin_liquidity_and_concentration(self):
        self.assertIn("THIN_OR_UNKNOWN_LIQUIDITY", hard_rejects(good(liquidity_usd=1000)))
        self.assertIn("HOLDER_CONCENTRATION", hard_rejects(good(top10_holder_pct=80)))
    def test_identity_chain_contract_not_ticker(self):
        self.assertEqual(good().identity, "base:0xabc")
    def test_snapshot_records_loser_too(self):
        c = good(honeypot=True); s = snapshot_record(c, score(c))
        self.assertEqual(s["decision"], "REJECT"); self.assertIn("HONEYPOT", s["hard_rejects"])
    def test_paper_basket_profit_lock(self):
        p = PaperPosition("base:0xabc", entry_price=0.005, entry_at_utc="2027-01-01T00:00:00Z")
        paper_basket_step(p, 0.01)   # 2x
        self.assertIn("2X_PRINCIPAL_OUT", p.events); self.assertAlmostEqual(p.realised_usd, 100.0)
        paper_basket_step(p, 0.05)   # 10x triggers 5x and 10x partials
        self.assertEqual(p.remaining_pct, 0.0)
    def test_low_score_reject(self):
        r = score(good(product_score=0, chart_score=0, catalyst_score=0, whale_accumulation=0,
                       volume_24h_usd=1000, holders=10, market_cap_usd=900_000_000))
        self.assertLess(r["score"], 65); self.assertEqual(r["verdict"], "REJECT_LOW_SCORE")

if __name__ == "__main__":
    unittest.main()

class HunterAnalyzerTests(unittest.TestCase):
    def test_analyzer_paper_candidate(self):
        from crypto_super_radar.mega_hunter import hunter_analyze
        c = good(); a = hunter_analyze(c, score(c))
        self.assertEqual(a["verdict"], "PAPER_BASKET_CANDIDATE")
    def test_analyzer_blocks_heavy_unlock_to_watch(self):
        from crypto_super_radar.mega_hunter import hunter_analyze
        c = good(unlock_30d_pct_supply=9); a = hunter_analyze(c, score(c))
        self.assertEqual(a["verdict"], "WATCH"); self.assertTrue(a["invalidation"])
    def test_analyzer_rejects_hard_reject(self):
        from crypto_super_radar.mega_hunter import hunter_analyze
        c = good(honeypot=True); a = hunter_analyze(c, score(c))
        self.assertEqual(a["verdict"], "REJECT")
