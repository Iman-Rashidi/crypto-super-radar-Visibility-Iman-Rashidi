"""Evidence-based whale behaviour, token-market context and Persian decision report.

Research-only. Never signs transactions, places orders, or asserts intent as fact.
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import quote

import requests

GECKO = "https://api.geckoterminal.com/api/v2"
DEXSCREENER = "https://api.dexscreener.com/latest/dex/tokens/"
BINANCE_TICKER = "https://api.binance.com/api/v3/ticker/price?symbol=SOLUSDT"
BINANCE_24H = "https://api.binance.com/api/v3/ticker/24hr"
GOOGLE_NEWS = "https://news.google.com/rss/search?q="
POSITIVE_TERMS = ("partnership", "integration", "launch", "listing", "adoption",
                  "upgrade", "funding", "approval", "collaboration", "launches")
NEGATIVE_TERMS = ("hack", "exploit", "rug", "scam", "investigation", "lawsuit",
                  "delist", "breach", "drain", "vulnerability", "fraud", "freeze")


def _number(value):
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _get_json(session, url, params=None, timeout=10):
    response = session.get(url, params=params, timeout=timeout,
                           headers={"User-Agent": "IndependentRadar/3.0"})
    response.raise_for_status()
    return response.json()


def _pool_metrics(attributes, pool_address, dex_id=None):
    tx = attributes.get("transactions") or {}
    h24 = tx.get("h24") or {}
    return {
        "status": "AVAILABLE",
        "source": "GECKOTERMINAL",
        "pool_address": pool_address,
        "pool_name": attributes.get("name"),
        "dex_id": dex_id,
        "price_usd": _number(attributes.get("base_token_price_usd")),
        "liquidity_usd": _number(attributes.get("reserve_in_usd")),
        "fdv_usd": _number(attributes.get("fdv_usd")),
        "market_cap_usd": _number(attributes.get("market_cap_usd")),
        "volume_24h_usd": _number((attributes.get("volume_usd") or {}).get("h24")),
        "buys_24h": h24.get("buys"),
        "sells_24h": h24.get("sells"),
        "price_change_5m_pct": _number((attributes.get("price_change_percentage") or {}).get("m5")),
        "price_change_1h_pct": _number((attributes.get("price_change_percentage") or {}).get("h1")),
        "price_change_6h_pct": _number((attributes.get("price_change_percentage") or {}).get("h6")),
        "price_change_24h_pct": _number((attributes.get("price_change_percentage") or {}).get("h24")),
        "pool_created_at": attributes.get("pool_created_at"),
        "snapshot_at": datetime.now(timezone.utc).isoformat(),
    }


def fetch_token_market(mint, session=None):
    session = session or requests
    errors = []
    try:
        payload = _get_json(session, f"{GECKO}/networks/solana/tokens/{mint}/pools",
                            params={"include": "base_token,quote_token,dex"}, timeout=12)
        pools = payload.get("data") or []
        ranked = []
        for item in pools:
            attrs = item.get("attributes") or {}
            reserve = _number(attrs.get("reserve_in_usd")) or 0
            ranked.append((reserve, item))
        if ranked:
            _, chosen = max(ranked, key=lambda x: x[0])
            attrs = chosen.get("attributes") or {}
            rel = chosen.get("relationships") or {}
            dex_id = ((rel.get("dex") or {}).get("data") or {}).get("id")
            pool_id = chosen.get("id") or ""
            pool_address = pool_id.split("_", 1)[-1] if "_" in pool_id else pool_id
            result = _pool_metrics(attrs, pool_address, dex_id)
            result["pools_discovered"] = len(pools)
            result["liquidity_ranked_pool_count"] = len(ranked)
            if result["price_usd"] is not None:
                return result
            errors.append("GECKOTERMINAL_PRICE_MISSING")
        else:
            errors.append("GECKOTERMINAL_NO_POOLS")
    except Exception as exc:
        errors.append("GECKOTERMINAL:" + type(exc).__name__)

    try:
        payload = _get_json(session, DEXSCREENER + mint, timeout=12)
        pairs = payload.get("pairs") or []
        pairs = [p for p in pairs if p.get("chainId") == "solana"]
        pairs.sort(key=lambda p: _number((p.get("liquidity") or {}).get("usd")) or 0, reverse=True)
        if pairs:
            p = pairs[0]
            tx = p.get("txns") or {}
            h24 = tx.get("h24") or {}
            pc = p.get("priceChange") or {}
            return {
                "status": "AVAILABLE", "source": "DEXSCREENER",
                "pool_address": p.get("pairAddress"), "pool_name": p.get("pairAddress"),
                "dex_id": p.get("dexId"), "price_usd": _number(p.get("priceUsd")),
                "liquidity_usd": _number((p.get("liquidity") or {}).get("usd")),
                "fdv_usd": _number(p.get("fdv")), "market_cap_usd": _number(p.get("marketCap")),
                "volume_24h_usd": _number((p.get("volume") or {}).get("h24")),
                "buys_24h": h24.get("buys"), "sells_24h": h24.get("sells"),
                "price_change_5m_pct": _number(pc.get("m5")),
                "price_change_1h_pct": _number(pc.get("h1")),
                "price_change_6h_pct": _number(pc.get("h6")),
                "price_change_24h_pct": _number(pc.get("h24")),
                "pool_created_at": p.get("pairCreatedAt"),
                "pools_discovered": len(pairs),
                "snapshot_at": datetime.now(timezone.utc).isoformat(),
            }
    except Exception as exc:
        errors.append("DEXSCREENER:" + type(exc).__name__)
    return {"status": "UNAVAILABLE", "errors": errors,
            "note": "قیمت و نقدینگی معتبر دریافت نشد؛ ارزش دلاری دارایی محاسبه نمی‌شود."}


def fetch_related_news(mint, symbol, name=None, session=None, limit=8):
    session = session or requests
    terms = [f'"{mint}"', f'"{symbol}"']
    if name and name.upper() != symbol.upper():
        terms.append(f'"{name}" crypto')
    query = " OR ".join(terms)
    try:
        response = session.get(GOOGLE_NEWS + quote(query) + "&hl=en-US&gl=US&ceid=US:en",
                               timeout=10, headers={"User-Agent": "IndependentRadar/3.0"})
        response.raise_for_status()
        root = ET.fromstring(response.content)
        items = []
        for item in root.findall(".//item")[:limit]:
            title = (item.findtext("title") or "").strip()
            description = (item.findtext("description") or "").strip()
            text = (title + " " + description).lower()
            pos = sum(term in text for term in POSITIVE_TERMS)
            neg = sum(term in text for term in NEGATIVE_TERMS)
            sentiment = "POSITIVE" if pos > neg else "NEGATIVE" if neg > pos else "NEUTRAL"
            items.append({
                "title": title, "description": re.sub("<[^>]+>", " ", description)[:500],
                "link": item.findtext("link"), "published_at": item.findtext("pubDate"),
                "source": (item.findtext("source") or "").strip(),
                "rule_based_tone": sentiment,
                "tone_confidence": "LOW",
                "relevance": "CONTRACT_OR_SYMBOL_QUERY_UNVERIFIED",
            })
        return {"status": "AVAILABLE" if items else "NO_MATCHES",
                "source": "GOOGLE_NEWS_RSS", "items": items,
                "note": "جست‌وجوی نماد ممکن است خبرهای هم‌نام را برگرداند؛ ارتباط هر خبر با قرارداد باید بررسی شود."}
    except Exception as exc:
        return {"status": "UNAVAILABLE", "reason": type(exc).__name__, "items": []}


def fetch_sol_price_usd(session=None):
    session = session or requests
    try:
        payload = _get_json(session, BINANCE_TICKER, timeout=8)
        return _number(payload.get("price"))
    except Exception:
        return None


def fetch_market_benchmarks(session=None):
    session = session or requests
    result = {}
    for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        try:
            row = _get_json(session, BINANCE_24H, params={"symbol": symbol}, timeout=8)
            result[symbol.replace("USDT", "")] = {
                "status": "AVAILABLE",
                "price_usd": _number(row.get("lastPrice")),
                "change_24h_pct": _number(row.get("priceChangePercent")),
                "quote_volume_24h_usd": _number(row.get("quoteVolume")),
            }
        except Exception as exc:
            result[symbol.replace("USDT", "")] = {"status": "UNAVAILABLE", "reason": type(exc).__name__}
    return result


def analyze_wallet_flows(target, market, sol_price_usd=None, sentiment=None, news=None, benchmarks=None):
    whales = target.get("whale_wallets") or []
    price = _number((market or {}).get("price_usd"))
    wallets = []
    totals = {"buy_candidate_token": 0.0, "sell_candidate_token": 0.0,
              "buy_candidate_events": 0, "sell_candidate_events": 0,
              "transfer_in_events": 0, "transfer_out_events": 0,
              "quote_usd_known": 0.0, "buy_quote_usd_known": 0.0,
              "sell_quote_usd_known": 0.0, "quote_usd_unknown_events": 0}
    for whale in whales:
        events = whale.get("recent_events") or []
        buys, sells, transfers_in, transfers_out = [], [], [], []
        for event in events:
            kind = event.get("interpretation")
            delta = _number(event.get("token_delta")) or 0.0
            quote = event.get("quote_asset_deltas") or {}
            usd_known = 0.0
            quote_known = False
            for asset, amount in quote.items():
                amount = _number(amount)
                if amount is None:
                    continue
                if asset in ("USDC", "USDT"):
                    usd_known = usd_known + abs(amount)
                    quote_known = True
                elif asset in ("WSOL", "SOL") and sol_price_usd is not None:
                    usd_known = usd_known + abs(amount) * sol_price_usd
                    quote_known = True
            normalized = dict(event)
            normalized["quote_value_usd"] = usd_known if quote_known else None
            normalized["historical_execution_price_usd_estimated"] = (
                usd_known / abs(delta) if quote_known and abs(delta) > 1e-15 else None
            )
            if kind == "BUY_CANDIDATE_UNVERIFIED":
                buys.append(normalized)
                totals["buy_candidate_token"] += max(delta, 0)
                totals["buy_candidate_events"] += 1
                if quote_known:
                    totals["quote_usd_known"] += usd_known
                    totals["buy_quote_usd_known"] += usd_known
                else:
                    totals["quote_usd_unknown_events"] += 1
            elif kind == "SELL_CANDIDATE_UNVERIFIED":
                sells.append(normalized)
                totals["sell_candidate_token"] += abs(min(delta, 0))
                totals["sell_candidate_events"] += 1
                if quote_known:
                    totals["quote_usd_known"] += usd_known
                    totals["sell_quote_usd_known"] += usd_known
                else:
                    totals["quote_usd_unknown_events"] += 1
            elif event.get("direction") == "INFLOW":
                transfers_in.append(normalized)
                totals["transfer_in_events"] += 1
            elif event.get("direction") == "OUTFLOW":
                transfers_out.append(normalized)
                totals["transfer_out_events"] += 1
        balance = _number(whale.get("token_balance"))
        buy_count, sell_count = len(buys), len(sells)
        price_change = _number((market or {}).get("price_change_24h_pct"))
        volume = _number((market or {}).get("volume_24h_usd"))
        liquidity = _number((market or {}).get("liquidity_usd"))
        market_buys = _number((market or {}).get("buys_24h"))
        market_sells = _number((market or {}).get("sells_24h"))
        market_buy_sell_ratio = market_buys / market_sells if market_buys is not None and market_sells and market_sells > 0 else None
        mood = _number((sentiment or {}).get("value"))
        news_items = (news or {}).get("items") or []
        negative_news = sum(x.get("rule_based_tone") == "NEGATIVE" for x in news_items)
        positive_news = sum(x.get("rule_based_tone") == "POSITIVE" for x in news_items)
        btc_change = _number(((benchmarks or {}).get("BTC") or {}).get("change_24h_pct"))
        sol_change = _number(((benchmarks or {}).get("SOL") or {}).get("change_24h_pct"))
        motive_evidence = []
        if price_change is not None:
            motive_evidence.append(f"تغییر قیمت توکن در ۲۴ساعت: {price_change:.2f}٪")
        if market_buy_sell_ratio is not None:
            motive_evidence.append(f"نسبت تعداد خرید/فروش بازار: {market_buy_sell_ratio:.2f}")
        if volume is not None and liquidity and liquidity > 0:
            motive_evidence.append(f"نسبت حجم ۲۴ساعت به نقدینگی: {volume / liquidity:.2f}")
        if btc_change is not None:
            motive_evidence.append(f"تغییر BTC در ۲۴ساعت: {btc_change:.2f}٪")
        if sol_change is not None:
            motive_evidence.append(f"تغییر SOL در ۲۴ساعت: {sol_change:.2f}٪")
        if mood is not None:
            motive_evidence.append(f"شاخص ترس و طمع کل بازار: {mood:.0f}")
        if negative_news:
            motive_evidence.append(f"تعداد خبرهای با لحن منفی ماشینی: {negative_news}")
        if positive_news:
            motive_evidence.append(f"تعداد خبرهای با لحن مثبت ماشینی: {positive_news}")
        if buy_count and not sell_count:
            behaviour = "BUY_PRESSURE_CANDIDATE"
            if price_change is not None and price_change < 0 and negative_news:
                motive = "سناریوی محتمل: خرید در افت هم‌زمان با فشار خبری منفی؛ می‌تواند انباشت خلاف‌روند باشد، اما احتمال انتقال/هج نیز منتفی نیست"
            elif price_change is not None and price_change < 0:
                motive = "سناریوی محتمل: خرید در افت یا میانگین‌کم‌کردن؛ برای تأیید باید تکرار خرید و برگشت قیمت دیده شود"
            elif price_change is not None and price_change > 0 and market_buy_sell_ratio is not None and market_buy_sell_ratio >= 1.2:
                motive = "سناریوی محتمل: موقعیت‌گیری روی مومنتوم صعودی؛ خطر تعقیب قیمت و ورود دیرهنگام وجود دارد"
            else:
                motive = "سناریوی محتمل: افزایش موجودی؛ جهت‌گیری و هدف معامله از نمونه محدود قابل تعیین نیست"
        elif sell_count and not buy_count:
            behaviour = "SELL_PRESSURE_CANDIDATE"
            if price_change is not None and price_change > 0:
                motive = "سناریوی محتمل: برداشت سود یا کاهش ریسک در قدرت قیمت؛ لزوماً به معنی دیدگاه نزولی بلندمدت نیست"
            elif price_change is not None and price_change < 0 and negative_news:
                motive = "سناریوی محتمل: خروج دفاعی در افت هم‌زمان با اخبار منفی؛ احتمال واکنش به ریسک خبر وجود دارد"
            elif price_change is not None and price_change < 0:
                motive = "سناریوی محتمل: کاهش ریسک/فروش در ضعف قیمت؛ ممکن است حدضرر، لیکوییدیشن یا انتقال باشد"
            else:
                motive = "سناریوی محتمل: کاهش موجودی؛ انگیزه توزیع، برداشت سود یا جابه‌جایی نامشخص است"
        elif buy_count and sell_count:
            behaviour = "TWO_WAY_FLOW_OR_ROTATION"
            motive = "سناریوی محتمل: چرخش موجودی، بازارسازی، آربیتراژ یا معاملات چندمرحله‌ای؛ توالی زمانی و خالص جریان لازم است"
        elif transfers_in or transfers_out:
            behaviour = "TRANSFER_ONLY_NO_TRADE_PROOF"
            motive = "انتقال دارایی مشاهده شده؛ خرید، فروش یا انگیزه معاملاتی از این شواهد قابل استنتاج نیست"
        else:
            behaviour = "NO_RECENT_ACTIVITY_EVIDENCE"
            motive = "نمونه تراکنش کافی وجود ندارد؛ درباره قصد کیف‌پول نتیجه‌گیری نمی‌شود"
        wallets.append({
            "wallet": whale.get("wallet"), "token_balance": balance,
            "supply_share_pct": _number(whale.get("supply_share_pct")),
            "current_value_usd_estimated": balance * price if balance is not None and price is not None else None,
            "token_accounts": whale.get("token_accounts") or [],
            "recent_buy_candidates": buys, "recent_sell_candidates": sells,
            "transfer_in_events": transfers_in, "transfer_out_events": transfers_out,
            "behaviour_candidate": behaviour,
            "motive_hypothesis": motive,
            "motive_evidence": motive_evidence,
            "motive_context": {"token_price_change_24h_pct": price_change,
                "market_buy_sell_count_ratio": market_buy_sell_ratio,
                "volume_24h_usd": volume, "liquidity_usd": liquidity,
                "global_fear_greed": mood, "negative_news_count": negative_news,
                "positive_news_count": positive_news, "btc_change_24h_pct": btc_change,
                "sol_change_24h_pct": sol_change},
            "motive_confidence": "LOW_UNVERIFIED",
            "event_coverage": "PARTIAL_RECENT_SIGNATURE_SAMPLE",
        })
    totals["net_candidate_token_flow"] = totals["buy_candidate_token"] - totals["sell_candidate_token"]
    totals["weighted_avg_buy_price_usd_estimated"] = (
        totals["buy_quote_usd_known"] / totals["buy_candidate_token"]
        if totals["buy_candidate_token"] > 0 and totals["buy_quote_usd_known"] > 0 else None
    )
    totals["weighted_avg_sell_price_usd_estimated"] = (
        totals["sell_quote_usd_known"] / totals["sell_candidate_token"]
        if totals["sell_candidate_token"] > 0 and totals["sell_quote_usd_known"] > 0 else None
    )
    if totals["buy_candidate_events"] + totals["sell_candidate_events"] == 0:
        state = "NO_VERIFIED_SWAP_EVIDENCE"
        confidence = "LOW"
    elif totals["net_candidate_token_flow"] > 0:
        state = "ACCUMULATION_CANDIDATE_UNVERIFIED"
        confidence = "MEDIUM" if totals["sell_candidate_events"] == 0 else "LOW"
    elif totals["net_candidate_token_flow"] < 0:
        state = "DISTRIBUTION_CANDIDATE_UNVERIFIED"
        confidence = "MEDIUM" if totals["buy_candidate_events"] == 0 else "LOW"
    else:
        state = "MIXED_OR_ROTATION"
        confidence = "LOW"
    return {
        "status": "PARTIAL_SAMPLE" if whales else "NO_WHALES",
        "classification": state, "confidence": confidence,
        "wallets_analyzed": len(wallets), "totals": totals, "wallets": wallets,
        "critical_note": "ورود/خروج توکن به‌تنهایی خرید/فروش نیست. فقط رویدادهای دارای تغییر مخالف دارایی مظنه و تطبیق دستور DEX نامزد خرید/فروش‌اند و همچنان تأییدنشده باقی می‌مانند.",
        "wallet_motive_note": "انگیزه‌های احتمالی صرفاً فرضیه کم‌اطمینان بر پایه جهت جریان و وضعیت بازارند؛ قصد واقعی، بهای تمام‌شده و ارتباط بین کیف‌پول‌ها از این داده‌ها معلوم نیست.",
    }


def compare_snapshots(current, previous):
    if not previous:
        return {"status": "NO_PREVIOUS_SNAPSHOT", "previous_snapshot_at": None,
                "compared_wallets": 0, "wallet_changes": []}
    current_targets = {x.get("token_address"): x for x in current.get("targets", [])}
    previous_targets = {x.get("token_address"): x for x in previous.get("targets", [])}
    rows = []
    skipped = []
    for mint, target in current_targets.items():
        old = previous_targets.get(mint)
        if not old:
            continue
        if target.get("coverage") != "FULL_PROGRAM_ACCOUNT_SCAN" or old.get("coverage") != "FULL_PROGRAM_ACCOUNT_SCAN":
            skipped.append({"symbol": target.get("symbol"), "reason": "PARTIAL_OR_UNMATCHED_HOLDER_COVERAGE"})
            continue
        old_wallets = {
            x.get("wallet"): x for x in (old.get("whale_wallets") or old.get("top_wallets") or [])
            if x.get("wallet")
        }
        new_wallets = {
            x.get("wallet"): x for x in (target.get("whale_wallets") or target.get("top_wallets") or [])
            if x.get("wallet")
        }
        for address in sorted(set(old_wallets) | set(new_wallets)):
            prior = old_wallets.get(address)
            wallet = new_wallets.get(address)
            before = _number(prior.get("token_balance")) if prior else None
            after = _number(wallet.get("token_balance")) if wallet else None
            if prior and wallet:
                if before is None or after is None:
                    continue
                delta = after - before
                classification = "BALANCE_INCREASE" if delta > 0 else "BALANCE_DECREASE" if delta < 0 else "UNCHANGED"
            elif wallet:
                delta = None
                classification = "NEW_IN_CURRENT_WHALE_SET_NOT_NEW_WALLET"
            else:
                delta = None
                classification = "NOT_IN_CURRENT_WHALE_SET_NOT_PROOF_OF_SELL"
            prior_share = _number(prior.get("supply_share_pct")) if prior else None
            current_share = _number(wallet.get("supply_share_pct")) if wallet else None
            rows.append({
                "symbol": target.get("symbol"), "wallet": address,
                "previous_balance": before, "current_balance": after,
                "balance_delta": delta,
                "change_pct": (delta / before * 100) if delta is not None and before else None,
                "previous_share_pct": prior_share, "current_share_pct": current_share,
                "classification": classification,
                "note": "مقایسه دو Snapshot کامل؛ افزایش/کاهش موجودی به‌تنهایی خرید یا فروش را ثابت نمی‌کند. ورود/خروج از فهرست نهنگ‌ها نیز به‌تنهایی به معنی ایجاد کیف‌پول یا فروش نیست.",
            })
    return {
        "status": "AVAILABLE" if rows else "NO_COMPARABLE_WALLETS",
        "previous_snapshot_at": previous.get("snapshot_at"),
        "compared_wallets": len(rows), "wallet_changes": rows,
        "skipped_targets": skipped,
        "coverage_rule": "ONLY_FULL_PROGRAM_ACCOUNT_SCAN_SNAPSHOTS",
    }


def build_decision(target, market, flows, technical, sentiment, news):
    price = _number((market or {}).get("price_usd"))
    liquidity = _number((market or {}).get("liquidity_usd"))
    fdv = _number((market or {}).get("fdv_usd"))
    volume = _number((market or {}).get("volume_24h_usd"))
    buys = _number((market or {}).get("buys_24h"))
    sells = _number((market or {}).get("sells_24h"))
    top = target.get("top_wallets") or []
    supply = _number(target.get("supply"))
    top1 = (_number(top[0].get("supply_share_pct")) if top else None)
    top10 = sum(_number(x.get("supply_share_pct")) or 0 for x in top[:10]) if top else None
    flow = (flows or {}).get("classification")
    tf = [x.get("trend") for x in (technical or {}).values() if x.get("status") == "AVAILABLE"]
    bullish_tf = tf.count("BULLISH")
    bearish_tf = tf.count("BEARISH")
    liquidity_to_fdv = liquidity / fdv if liquidity is not None and fdv and fdv > 0 else None
    buy_sell_ratio = buys / sells if buys is not None and sells and sells > 0 else None
    risk_flags = []
    mint_authority = target.get("mint_authority")
    freeze_authority = target.get("freeze_authority")
    extensions = target.get("mint_extensions") or []
    extension_names = [
        str(x.get("extension") or x.get("type") or x.get("name") or "")
        for x in extensions if isinstance(x, dict)
    ]
    contract_risk = {
        "mint_authority_active": bool(mint_authority),
        "freeze_authority_active": bool(freeze_authority),
        "extensions": extension_names,
        "assessment": "HIGHER_CONTROL_RISK" if mint_authority or freeze_authority or extension_names else "NO_OBVIOUS_AUTHORITY_FLAG",
        "note": "این ارزیابی فقط فیلدهای قابل‌خواندن Mint را بررسی می‌کند؛ ممیزی کامل قرارداد/برنامه و اختیارات مدیر نیست.",
    }
    if mint_authority:
        risk_flags.append("اختیار ضرب توکن هنوز فعال است")
    if freeze_authority:
        risk_flags.append("اختیار Freeze حساب‌ها هنوز فعال است")
    if any("permanent" in x.lower() or "transferfee" in x.lower() or "transfer_fee" in x.lower() for x in extension_names):
        risk_flags.append("افزونه Token-2022 با اثر بالقوه بر کنترل/کارمزد انتقال وجود دارد")
    if target.get("status") != "AVAILABLE":
        risk_flags.append("کشف هولدر کامل نیست")
    if price is None:
        risk_flags.append("قیمت دلاری معتبر در دسترس نیست")
    if liquidity is None or liquidity <= 0:
        risk_flags.append("نقدینگی معتبر در دسترس نیست")
    if top1 is not None and top1 >= 50:
        risk_flags.append("تمرکز بسیار شدید در مالک اول؛ احتمال خزانه/LP/مالکیت قراردادی باید بررسی شود")
    elif top1 is not None and top1 >= 20:
        risk_flags.append("تمرکز بالا در مالک اول")
    if liquidity_to_fdv is not None and liquidity_to_fdv < 0.03:
        risk_flags.append("نقدینگی کمتر از ۳٪ FDV")
    if (news or {}).get("status") == "UNAVAILABLE":
        risk_flags.append("پوشش خبر در دسترس نیست")
    if flow == "DISTRIBUTION_CANDIDATE_UNVERIFIED":
        risk_flags.append("جریان فروش نامزد و تأییدنشده مشاهده شده")
    if flow == "NO_VERIFIED_SWAP_EVIDENCE":
        risk_flags.append("خرید/فروش نهنگ از شواهد موجود اثبات نشده")
    score = 50
    score_components = []
    if flow == "ACCUMULATION_CANDIDATE_UNVERIFIED":
        score += 12
        score_components.append({"factor": "whale_flow", "delta": 12, "evidence": "نامزد انباشت؛ خریدها هنوز تأییدنشده"})
    elif flow == "DISTRIBUTION_CANDIDATE_UNVERIFIED":
        score -= 15
        score_components.append({"factor": "whale_flow", "delta": -15, "evidence": "نامزد توزیع؛ فروش‌ها هنوز تأییدنشده"})
    if bullish_tf > bearish_tf:
        delta = min(10, (bullish_tf - bearish_tf) * 4)
        score += delta
        score_components.append({"factor": "multi_timeframe_trend", "delta": delta})
    elif bearish_tf > bullish_tf:
        delta = -min(10, (bearish_tf - bullish_tf) * 4)
        score += delta
        score_components.append({"factor": "multi_timeframe_trend", "delta": delta})
    if buy_sell_ratio is not None:
        delta = 5 if buy_sell_ratio >= 1.25 else -5 if buy_sell_ratio <= 0.8 else 0
        score += delta
        score_components.append({"factor": "dex_buy_sell_count", "delta": delta, "ratio": buy_sell_ratio})
    mood = _number((sentiment or {}).get("value"))
    if mood is not None and mood <= 20:
        score -= 5
        score_components.append({"factor": "global_fear", "delta": -5, "value": mood})
        risk_flags.append("ترس شدید در احساسات کل بازار؛ ریسک نوسان و نقدشوندگی بالاتر")
    elif mood is not None and mood >= 80:
        score -= 5
        score_components.append({"factor": "global_greed", "delta": -5, "value": mood})
        risk_flags.append("طمع شدید بازار؛ خطر تعقیب قیمت و خرید هیجانی")
    news_items = (news or {}).get("items") or []
    negative_news = sum(x.get("rule_based_tone") == "NEGATIVE" for x in news_items)
    positive_news = sum(x.get("rule_based_tone") == "POSITIVE" for x in news_items)
    if negative_news >= 2:
        score -= 8
        score_components.append({"factor": "news_tone", "delta": -8, "negative_items": negative_news})
        risk_flags.append("چند خبر با لحن منفی ماشینی؛ ارتباط و صحت خبرها باید دستی/منبعی تأیید شود")
    elif positive_news >= 2:
        score += 3
        score_components.append({"factor": "news_tone", "delta": 3, "positive_items": positive_news})
    if liquidity_to_fdv is not None and liquidity_to_fdv < 0.03:
        score -= 10
        score_components.append({"factor": "liquidity_depth", "delta": -10})
    elif liquidity_to_fdv is not None and liquidity_to_fdv >= 0.10:
        score += 4
        score_components.append({"factor": "liquidity_depth", "delta": 4})
    if top1 is not None and top1 >= 50:
        score -= 30
        score_components.append({"factor": "top_holder_concentration", "delta": -30})
    elif top1 is not None and top1 >= 20:
        score -= 15
        score_components.append({"factor": "top_holder_concentration", "delta": -15})
    score = max(0, min(100, round(score)))
    if price is None or liquidity is None or target.get("status") != "AVAILABLE":
        signal = "NO_SIGNAL_INSUFFICIENT_DATA"
        score = None
    elif top1 is not None and top1 >= 50:
        signal = "EXTREME_CONCENTRATION_RISK"
    elif flow == "DISTRIBUTION_CANDIDATE_UNVERIFIED" and bearish_tf >= 2:
        signal = "DISTRIBUTION_RISK_WATCH"
    elif flow == "ACCUMULATION_CANDIDATE_UNVERIFIED" and bullish_tf >= 2 and score >= 60:
        signal = "ACCUMULATION_WATCH_NOT_ENTRY"
    elif score <= 30:
        signal = "RISK_OFF_WATCH"
    else:
        signal = "WAIT_FOR_CONFIRMATION"
    return {
        "signal": signal, "score_0_100": score,
        "score_components": score_components,
        "confidence": "LOW" if flow == "NO_VERIFIED_SWAP_EVIDENCE" or price is None else "LOW_TO_MEDIUM",
        "model": "RULE_BASED_EVIDENCE_HEURISTIC_V1_NOT_BACKTESTED",
        "contract_risk": contract_risk,
        "technical_bullish_timeframes": bullish_tf,
        "technical_bearish_timeframes": bearish_tf,
        "top1_concentration_pct": top1, "top10_concentration_pct": top10,
        "liquidity_to_fdv_ratio": liquidity_to_fdv,
        "buy_sell_transaction_count_ratio": buy_sell_ratio,
        "risk_flags": risk_flags,
        "recommended_action": (
            "فعلاً ورود نکن؛ ابتدا مالک اول، خزانه و استخر نقدینگی را از هم تفکیک و خرید/فروش را با تراکنش و دارایی مظنه تأیید کن."
            if signal == "EXTREME_CONCENTRATION_RISK" else
            "ریسک توزیع را زیر نظر بگیر؛ تا تأیید جریان فروش و شکست ساختار قیمت، سیگنال فروش قطعی صادر نکن."
            if signal == "DISTRIBUTION_RISK_WATCH" else
            "فقط در فهرست مراقبت قرار بده؛ ورود تنها پس از تأیید چندتایم‌فریمی، نقدینگی کافی و خرید واقعی نهنگ بررسی شود."
            if signal == "ACCUMULATION_WATCH_NOT_ENTRY" else
            "صبر کن؛ شواهد فعلی برای تصمیم جهت‌دار کافی نیست."
            if signal == "WAIT_FOR_CONFIRMATION" else
            "ریسک بازار بالاست؛ از ورود عجولانه خودداری کن و منتظر بهبود نقدینگی و ساختار قیمت بمان."
            if signal == "RISK_OFF_WATCH" else
            "هیچ سیگنالی صادر نکن؛ ابتدا داده قیمت، نقدینگی و پوشش هولدر را کامل کن."
        ),
        "not_financial_advice": True,
    }


def build_persian_report(target, market, flows, technical, sentiment, news, decision, history=None, benchmarks=None):
    def fmt(value, digits=4):
        value = _number(value)
        return f"{value:,.{digits}f}" if value is not None else "ناموجود"
    lines = [
        f"🐋 گزارش رفتار نهنگ و تحلیل بازار · {target.get('symbol')}",
        f"زمان: {datetime.now(timezone.utc).isoformat()} · شبکه: Solana",
        f"قرارداد: {target.get('token_address')}",
        f"وضعیت کشف: {target.get('status')} · پوشش: {target.get('coverage')} · هولدر یکتا: {target.get('holders_discovered')}",
        "",
        "۱) ارزش واقعی/برآوردی دارایی",
        f"عرضه گزارش‌شده: {fmt(target.get('supply'), 6)} · قیمت فعلی USD: {fmt((market or {}).get('price_usd'), 10)}",
        f"نقدینگی USD: {fmt((market or {}).get('liquidity_usd'), 2)} · FDV: {fmt((market or {}).get('fdv_usd'), 2)} · حجم ۲۴ساعت: {fmt((market or {}).get('volume_24h_usd'), 2)}",
        "ارزش دلاری موجودی هر کیف‌پول با قیمت فعلی برآورد می‌شود؛ ارزش تاریخی معامله فقط وقتی قابل محاسبه است که دارایی مظنه در تراکنش دیده شود.",
        "",
        "۲) رفتار نهنگ‌ها",
        f"طبقه‌بندی جریان: {flows.get('classification')} · اطمینان: {flows.get('confidence')} · کیف‌پول بررسی‌شده: {flows.get('wallets_analyzed')}",
        f"نامزد خرید: {flows['totals']['buy_candidate_events']} رویداد / {fmt(flows['totals']['buy_candidate_token'], 4)} توکن",
        f"نامزد فروش: {flows['totals']['sell_candidate_events']} رویداد / {fmt(flows['totals']['sell_candidate_token'], 4)} توکن",
        f"ارزش مظنه قابل محاسبه نامزد خرید/فروش: {fmt(flows['totals'].get('buy_quote_usd_known'), 2)}/{fmt(flows['totals'].get('sell_quote_usd_known'), 2)} دلار · میانگین قیمت خرید/فروش برآوردی: {fmt(flows['totals'].get('weighted_avg_buy_price_usd_estimated'), 10)}/{fmt(flows['totals'].get('weighted_avg_sell_price_usd_estimated'), 10)} دلار",
        f"ورود/خروج انتقالی غیرمعامله‌ای یا نامشخص: {flows['totals']['transfer_in_events']}/{flows['totals']['transfer_out_events']}",
        flows.get("critical_note", ""),
        "",
        "۳) تکنیکال چندبازه‌ای",
    ]
    for tf, row in (technical or {}).items():
        if row.get("status") == "AVAILABLE":
            lines.append(f"{tf}: روند {row.get('trend')}، RSI {fmt(row.get('rsi14'), 1)}، EMA20 {fmt(row.get('ema20'))}، EMA50 {fmt(row.get('ema50'))}، MACD {fmt(row.get('macd'), 8)}، حجم نسبی {fmt(row.get('volume_ratio'), 2)}، ATR% {fmt(row.get('atr_pct'), 2)}، سقف/کف ۲۰ کندل {fmt(row.get('recent_high_20'))}/{fmt(row.get('recent_low_20'))}، الگو {row.get('candlestick_pattern')}")
        else:
            lines.append(f"{tf}: داده ناموجود/ناکافی")
    lines += [
        "",
        "۴) روان‌شناسی بازار و اخبار",
        f"شاخص Fear & Greed کلی بازار: {(sentiment or {}).get('value', 'ناموجود')} · {(sentiment or {}).get('classification', (sentiment or {}).get('status', 'ناموجود'))}",
        "این شاخص احساسات کل بازار است و جایگزین احساسات اختصاصی توکن نیست.",
        "احساسات شبکه‌های اجتماعی: داده معتبر متصل نیست؛ از تعداد لایک/پست یا شایعه، احساسات ساختگی تولید نمی‌شود.",
    ]
    for asset, row in (benchmarks or {}).items():
        lines.append(f"بازار مرجع {asset}: قیمت ${fmt(row.get('price_usd'), 4)} · تغییر ۲۴ساعت {fmt(row.get('change_24h_pct'), 2)}٪ · حجم {fmt(row.get('quote_volume_24h_usd'), 0)} دلار")
    lines += [
    ]
    news_items = (news or {}).get("items") or []
    if news_items:
        for item in news_items[:5]:
            lines.append(f"خبر: {item.get('title')} · لحن ماشینی کم‌اطمینان: {item.get('rule_based_tone')} · {item.get('published_at')}")
    else:
        lines.append("خبر مرتبط تأییدشده در منبع متصل موجود نیست؛ این به معنی نبود خبر نیست.")
    lines += [
        "",
        "۵) تمرکز عرضه و ریسک",
        f"تمرکز مالک اول: {fmt(decision.get('top1_concentration_pct'), 2)}٪ · تمرکز ۱۰ مالک اول: {fmt(decision.get('top10_concentration_pct'), 2)}٪",
        "این درصدها پیش از شناسایی قطعی صرافی، خزانه، استخر و کیف‌پول قراردادی هستند.",
        "هشدارها: " + ("؛ ".join(decision.get("risk_flags") or []) or "هشدار ویژه ثبت نشد"),
        "",
        "۶) سیگنال و اقدام پیشنهادی",
        f"سیگنال: {decision.get('signal')} · امتیاز: {decision.get('score_0_100') if decision.get('score_0_100') is not None else 'غیرقابل محاسبه'} از ۱۰۰",
        f"اقدام: {decision.get('recommended_action')}",
        "",
        "۷) فرضیه انگیزه کیف‌پول‌ها",
    ]
    for wallet in flows.get("wallets", []):
        lines.append(
            f"مالک {wallet.get('wallet')} · موجودی {fmt(wallet.get('token_balance'), 4)} · سهم {fmt(wallet.get('supply_share_pct'), 3)}٪ · ارزش فعلی برآوردی ${fmt(wallet.get('current_value_usd_estimated'), 2)}"
        )
        lines.append(f"رفتار: {wallet.get('behaviour_candidate')} · فرضیه انگیزه: {wallet.get('motive_hypothesis')} · اطمینان: {wallet.get('motive_confidence')}")
        if wallet.get("motive_evidence"):
            lines.append("شواهد زمینه‌ای: " + "؛ ".join(wallet.get("motive_evidence", [])))
        lines.append(f"تعداد نامزد خرید/فروش: {len(wallet.get('recent_buy_candidates', []))}/{len(wallet.get('recent_sell_candidates', []))} · انتقال ورودی/خروجی: {len(wallet.get('transfer_in_events', []))}/{len(wallet.get('transfer_out_events', []))}")
        all_events = (wallet.get("recent_buy_candidates", []) + wallet.get("recent_sell_candidates", [])
                      + wallet.get("transfer_in_events", []) + wallet.get("transfer_out_events", []))
        for event in all_events:
            block_time = event.get("block_time")
            try:
                event_time = datetime.fromtimestamp(float(block_time), timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            except (TypeError, ValueError, OverflowError, OSError):
                event_time = "زمان ناموجود"
            delta = fmt(event.get("token_delta"), 8)
            quote = "، ".join(f"{asset}: {fmt(amount, 8)}" for asset, amount in (event.get("quote_asset_deltas") or {}).items()) or "مظنه نامشخص"
            signature = event.get("signature") or "امضا ناموجود"
            lines.append(f"رویداد {event.get('interpretation')} · زمان {event_time} · تغییر مالک {delta} توکن · مظنه {quote} · ارزش مظنه برآوردی {fmt(event.get('quote_value_usd'), 4)} دلار · قیمت اجرای تاریخی برآوردی {fmt(event.get('historical_execution_price_usd_estimated'), 10)} دلار/توکن · امضا {signature} · https://solscan.io/tx/{signature}")
    lines += [
        "",
        "۸) مقایسه با اجرای قبلی",
        f"وضعیت تاریخچه: {(history or {}).get('status', 'در دسترس نیست')} · تعداد کیف‌پول‌های قابل مقایسه: {(history or {}).get('compared_wallets', 0)}",
        "تغییر موجودی بین دو Snapshot به‌تنهایی خرید یا فروش را ثابت نمی‌کند.",
    ]
    for change in (history or {}).get("wallet_changes", [])[:12]:
        lines.append(
            f"تغییر {change.get('wallet')} · موجودی قبلی {fmt(change.get('previous_balance'), 4)} · فعلی {fmt(change.get('current_balance'), 4)} · خالص {fmt(change.get('balance_delta'), 4)} توکن · تغییر سهم {fmt((change.get('current_share_pct') or 0) - (change.get('previous_share_pct') or 0), 4)} واحد درصد · {change.get('classification')}"
        )
    lines += [
        "",
        "مرز اطمینان: هدف ذهنی نهنگ قابل مشاهده مستقیم نیست. گزارش فقط سناریوهای محتمل را از روی شواهد می‌سازد؛ هیچ سفارش یا معامله‌ای انجام نمی‌شود.",
    ]
    return "\n".join(lines)
