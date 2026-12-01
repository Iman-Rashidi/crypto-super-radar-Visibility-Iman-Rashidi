import json
import time
import unittest

from independent_radar.engine import RadarEngine, score_pair
from independent_radar.market_intelligence import MarketIntelligence


def pair_fixture(liquidity=25000, volume24=120000, volume1h=9000):
    return {
        "chainId": "solana",
        "baseToken": {"name": "Test Token", "symbol": "TEST", "address": "MintAddress123"},
        "quoteToken": {"name": "SOL", "symbol": "SOL", "address": "So11111111111111111111111111111111111111112"},
        "pairAddress": "PoolAddress123",
        "url": "https://dexscreener.com/solana/PoolAddress123",
        "priceUsd": "0.001",
        "liquidity": {} if liquidity is None else {"usd": liquidity},
        "volume": {"h24": volume24, "h1": volume1h},
        "priceChange": {"h1": 3, "h24": 15},
        "txns": {"h1": {"buys": 2000, "sells": 100}},
        "pairCreatedAt": int((time.time() - 3600) * 1000),
        "fdv": 100000,
    }


class IndependentRadarReportIntegrityTests(unittest.TestCase):
    def test_missing_liquidity_blocks_qualification_and_is_not_zero_filled(self):
        pair = pair_fixture(liquidity=None)
        result = score_pair(pair)
        self.assertEqual(result["status"], "DATA_INSUFFICIENT")
        self.assertIn("LIQUIDITY_UNKNOWN", result["risk_flags"])
        self.assertEqual(result["score_components"]["transaction_count_bias"], 0)

    def test_extreme_turnover_is_a_risk_not_a_strength(self):
        pair = pair_fixture(liquidity=1000, volume24=200000, volume1h=10000)
        result = score_pair(pair)
        self.assertIn("EXTREME_VOLUME_LIQUIDITY_RATIO", result["risk_flags"])
        row = {
            "raw_json": json.dumps(pair),
            "price_usd": 0.001,
            "liquidity_usd": 1000,
            "volume_24h_usd": 200000,
            "fdv_usd": 100000,
            "token_name": "Test Token",
            "token_symbol": "TEST",
            "chain_id": "solana",
            "token_address": "MintAddress123",
            "last_seen_at": "2026-12-01T04:00:00+00:00",
            "score": result["score"],
            "status": result["status"],
        }
        report = RadarEngine.build_token_report(row)
        self.assertFalse(any("نسبت حجم" in item for item in report["strengths"]))
        self.assertTrue(any("واش‌ترید" in item for item in report["risks"]))
        self.assertIn("NOT VERIFIED", report["whale"])

    def test_transaction_counts_are_not_described_as_whale_flow(self):
        pair = pair_fixture()
        row = {
            "raw_json": json.dumps(pair), "price_usd": 0.001,
            "liquidity_usd": 25000, "volume_24h_usd": 120000,
            "fdv_usd": 100000, "token_name": "Test Token",
            "token_symbol": "TEST", "chain_id": "solana",
            "token_address": "MintAddress123", "last_seen_at": "2026-12-01T04:00:00+00:00",
            "score": 50, "status": "WATCH",
        }
        message = RadarEngine.format_token_report_telegram(row)
        self.assertIn("NOT VERIFIED", message)
        self.assertIn("این نسبت، حجم دلاری یا جریان کیف‌پول نیست", message)
        self.assertIn("اجزای امتیاز", message)

    def test_market_report_never_prints_missing_indicators_as_zero(self):
        report = {
            "asset": "TEST", "chain": "solana", "snapshot_at": "2026-12-01T04:00:00+00:00",
            "multi_timeframe_bias": "UNKNOWN", "timeframe_coverage_pct": 0,
            "technical": {"1h": {"status": "AVAILABLE", "trend": "MIXED",
                "rsi14": None, "ema20": None, "ema50": None, "macd": None,
                "atr_pct": None, "candlestick_pattern": None, "volume_ratio": None,
                "recent_high_20": None, "recent_low_20": None}},
            "derivatives": {"status": "UNAVAILABLE"},
            "holders": {"holder_count": None, "top10_account_concentration_pct": None,
                "wallet_activity": []},
            "whale": {"status": "UNKNOWN", "note": "ردیابی نهنگ‌ها تأیید نشده است."},
            "market_psychology": {"status": "UNAVAILABLE"},
            "related_news": [],
        }
        message = MarketIntelligence.format_persian(report)
        self.assertIn("EMA20 ناموجود", message)
        self.assertIn("NOT VERIFIED", message)
        self.assertIn("نه احساسات اختصاصی این توکن", message)

    def test_future_pool_creation_time_is_unknown_not_zero_age(self):
        pair = pair_fixture()
        pair["pairCreatedAt"] = int((time.time() + 600) * 1000)
        result = score_pair(pair)
        self.assertIsNone(result["age_hours"])
        self.assertIn("VERY_NEW_OR_UNKNOWN_AGE", result["risk_flags"])
        self.assertEqual(result["status"], "NEW_UNVERIFIED")

    def test_future_snapshot_is_not_reported_as_fresh(self):
        pair = pair_fixture()
        future = time.time() + 600
        from datetime import datetime, timezone
        snapshot = datetime.fromtimestamp(future, timezone.utc).isoformat()
        row = {
            "raw_json": json.dumps(pair), "price_usd": 0.001,
            "liquidity_usd": 25000, "volume_24h_usd": 120000,
            "fdv_usd": 100000, "token_name": "Test Token",
            "token_symbol": "TEST", "chain_id": "solana",
            "token_address": "MintAddress123", "last_seen_at": snapshot,
            "score": 50, "status": "WATCH",
        }
        report = RadarEngine.build_token_report(row)
        self.assertIn("در آینده است", report["freshness"])


if __name__ == "__main__":
    unittest.main()
