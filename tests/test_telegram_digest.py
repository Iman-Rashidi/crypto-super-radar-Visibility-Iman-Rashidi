import unittest
from independent_radar.telegram_digest import build_cycle_digest,MAX_TELEGRAM_UTF16

class TelegramDigestTests(unittest.TestCase):
    def test_digest_has_all_required_sections_and_fits_one_message(self):
        item={"guid":"n1","title_fa":"خبر مهم","source":"Reuters","url":"https://example.com","published_at":"2026-12-01",
          "priority":"HIGH","event_type":"MACRO","event_label_fa":"اقتصاد کلان","direction":"MIXED","impact_score":70,
          "confidence_score":60,"affected_assets":["BTC"],"analysis_fa":"تحلیل","bull_case_fa":"مثبت","bear_case_fa":"منفی",
          "market_reaction_fa":"واکنش ناموجود","corroborating_sources":["reuters.com"]}
        token={"token_symbol":"ABC","chain_id":"solana","score":80,"status":"EARLY_SIGNAL","price_usd":"0.01",
          "liquidity_usd":50000,"volume_24h_usd":100000,"token_address":"Contract123","pair_url":"https://dexscreener.com"}
        message=build_cycle_digest([item],[token])
        for phrase in ("اخبار و رویدادهای اثرگذار","سیگنال‌ها و توکن‌های مرتبط","جریان نهنگ‌ها و آدرس والت‌ها","NO_TRADE","Contract123"):
            self.assertIn(phrase,message)
        self.assertLessEqual(len(message.encode("utf-16-le"))//2,MAX_TELEGRAM_UTF16)
    def test_no_fake_whale_claim_from_aggregate_counts(self):
        message=build_cycle_digest([],[])
        self.assertIn("آمار عمومی معاملات خرید/فروش",message)
        self.assertIn("آدرس والت نهنگِ تأییدشده",message)
    def test_wallet_activity_is_not_mislabelled_as_buy_or_sell(self):
        message=build_cycle_digest([],[],{"wallet_activity":[{"wallet":"WalletABC","token_balance":1000,
          "recent_events":[{"direction":"INFLOW","token_delta":50,"interpretation":"TRANSFER_OR_OTHER","signature":"SigABC"}]}]})
        self.assertIn("WalletABC",message)
        self.assertIn("خرید یا فروش اثبات نشده",message)
    def test_html_is_escaped(self):
        message=build_cycle_digest([{"title_fa":"<script>x</script>","source":"x","url":"https://x",
          "priority":"HIGH","impact_score":1,"confidence_score":1,"analysis_fa":"x","bull_case_fa":"x",
          "bear_case_fa":"x","affected_assets":[]}],[])
        self.assertNotIn("<script>",message)
