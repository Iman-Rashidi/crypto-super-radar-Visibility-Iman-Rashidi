from independent_radar.telegram_digest import build_cycle_digest
def test_stats_and_dump_warning():
    tok={"token_symbol":"SOMM","chain_id":"solana","score":30,"status":"POSSIBLE_DUMP",
         "price_usd":0.00001146,"liquidity_usd":6051.3,"volume_24h_usd":64871.4,
         "token_address":"Af2LTQN3R9w439LcakdNJ6Ksx7YuzphgqWtoTpcgpump","pair_url":"https://x",
         "risk_flags":["LOW_LIQUIDITY","NEGATIVE_1H_REVERSAL"]}
    m=build_cycle_digest([],[tok],stats={"screened_profiles":80,"supported_profiles":40,"found":12})
    assert "پروفایل غربال‌شده: 80" in m and "نامزد ثبت‌شده: 12" in m
    assert "هشدار، نه سیگنال خرید" in m and "نقدینگی کم" in m
    assert "NO_TRADE" in m
def test_scan_filters_supported_before_limit():
    import inspect
    from independent_radar.engine import RadarEngine
    src=inspect.getsource(RadarEngine.scan_latest)
    assert "supported[:max(1,min(limit,60))]" in src
