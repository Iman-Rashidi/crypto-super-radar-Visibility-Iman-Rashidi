"""Persian crypto news radar. RSS discovery is not treated as proof of official endorsement."""
from __future__ import annotations

import html
import json
import os
import re
import sqlite3
from difflib import SequenceMatcher
import xml.etree.ElementTree as ET
from hashlib import sha1
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import requests
from independent_radar.market_analyst import OFFICIAL_DOMAINS, TRUSTED_MEDIA, analyze_news, fetch_market_reaction

GOOGLE_NEWS = "https://news.google.com/rss/search"
FALLBACK_FEEDS = (
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("The Block", "https://www.theblock.co/rss.xml"),
    ("Decrypt", "https://decrypt.co/feed"),
    ("CryptoSlate", "https://cryptoslate.com/feed/"),
    ("Ethereum Foundation", "https://blog.ethereum.org/en/feed.xml"),
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("SEC", "https://www.sec.gov/news/pressreleases.rss"),
    ("BLS", "https://www.bls.gov/feed/bls_latest.rss"),
    ("BEA", "https://www.bea.gov/news/current-releases-rss-feed"),
    ("ECB", "https://www.ecb.europa.eu/rss/press.html"),
    ("CFTC", "https://www.cftc.gov/PressRoom/PressReleases/rss.xml"),
)
QUERIES = (
    '"Elon Musk" (Dogecoin OR crypto OR token)',
    '(crypto token OR memecoin) (launch OR announcement) CEO',
    'crypto exchange token listing announcement',
    'cryptocurrency (rug pull OR liquidity drain OR dump)',
    'crypto project official partnership token announcement',
    'Federal Reserve FOMC interest rate decision inflation CPI PCE',
    'US jobs report nonfarm payroll unemployment data markets',
    'stock market earnings guidance merger acquisition major company',
    'tariffs geopolitical shock oil gold stock market',
    'Nasdaq S&P 500 DAX market moving financial news',
)
TRUSTED_DOMAINS = OFFICIAL_DOMAINS
MAX_AGE_HOURS = 24


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _clean(value):
    value = html.unescape(str(value or ""))
    value = re.sub(r"<script[^>]*>.*?</script>|<style[^>]*>.*?</style>", " ", value, flags=re.I | re.S)
    value = re.sub(r"<[^>]+>", " ", value)
    return " ".join(value.split())


def _domain(value):
    try:
        return (urlparse(value).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def _is_trusted(domain):
    return any(domain == host or domain.endswith("." + host) for host in TRUSTED_DOMAINS)


class NewsRadar:
    def __init__(self, db_path, session=None):
        self.db_path = str(db_path)
        self.session = session or requests
        with sqlite3.connect(self.db_path, timeout=20) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS news_items(
                guid TEXT PRIMARY KEY, title TEXT NOT NULL, title_fa TEXT, summary_fa TEXT,
                url TEXT NOT NULL, source TEXT, source_domain TEXT, source_tier TEXT NOT NULL,
                published_at TEXT, category TEXT NOT NULL, first_seen_at TEXT NOT NULL,
                alerted_at TEXT, event_key TEXT, event_type TEXT, priority TEXT,
                impact_score INTEGER, confidence_score INTEGER, direction TEXT,
                affected_assets_json TEXT, analysis_fa TEXT, market_reaction_json TEXT)""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(news_items)").fetchall()}
            migrations = {
                "event_key": "TEXT", "event_type": "TEXT", "priority": "TEXT",
                "impact_score": "INTEGER", "confidence_score": "INTEGER", "direction": "TEXT",
                "affected_assets_json": "TEXT", "analysis_fa": "TEXT", "market_reaction_json": "TEXT",
                "bull_case_fa": "TEXT", "bear_case_fa": "TEXT", "market_reaction_fa": "TEXT",
                "corroborating_sources_json": "TEXT", "source_quality": "INTEGER", "event_label_fa": "TEXT",
            }
            for name, kind in migrations.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE news_items ADD COLUMN {name} {kind}")
            db.execute("CREATE INDEX IF NOT EXISTS idx_news_event_key ON news_items(event_key)")

    def _translate(self, text):
        text = _clean(text)[:1200]
        if not text:
            return ""
        try:
            response = self.session.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "auto", "tl": "fa", "dt": "t", "q": text},
                timeout=12,
            )
            response.raise_for_status()
            payload = response.json()
            translated = _clean("".join(part[0] for part in (payload[0] or []) if part and part[0]))
            if len(re.findall(r"[\u0600-\u06FF]", translated)) < 3:
                return ""
            return translated
        except Exception:
            return ""

    @staticmethod
    def _is_low_value_content(title, description=""):
        text = (_clean(title) + " " + _clean(description)).lower()
        return any(term in text for term in (
            "defi basics", "defi 101", "what is defi", "what is bitcoin",
            "beginner guide", "beginners guide", "basics of", "tutorial",
            "how to use", "learn about", "explained for beginners",
        ))

    @staticmethod
    def _extract_tickers(title, description=""):
        text = _clean(title) + " " + _clean(description)
        known = {"BITCOIN":"BTC","BTC":"BTC","ETHEREUM":"ETH","ETHER":"ETH","ETH":"ETH",
                 "SOLANA":"SOL","SOL":"SOL","RIPPLE":"XRP","XRP":"XRP","DOGECOIN":"DOGE","DOGE":"DOGE"}
        found = {known[w] for w in re.findall(r"\b[A-Z][A-Z0-9]{1,9}\b", text) if w in known}
        lowered = text.lower()
        for phrase, ticker in (("bitcoin","BTC"),("ethereum","ETH"),("ether","ETH"),
                               ("solana","SOL"),("ripple","XRP"),("dogecoin","DOGE")):
            if re.search(r"\b" + phrase + r"\b", lowered):
                found.add(ticker)
        found.update(re.findall(r"\$([A-Z][A-Z0-9]{1,9})\b", text))
        return sorted(t for t in found if t not in {"SEC","ETF","CEO","CFTC","FOMC","CPI","PCE","GDP","USD","DAX","FED"})

    def _hunt_news_tokens(self, tickers):
        results = []
        diagnostics = {"queries": 0, "matched_pairs": 0, "errors": []}
        equity_tickers = {"NVDA","AAPL","MSFT","AMZN","GOOGL","META","TSLA","COIN",
            "MSTR","AVGO","AMD","NFLX","JPM","BAC","WMT","ORCL","NASDAQ","DAX"}
        for ticker in tickers:
            # Listed equities and macro indices are checked against market data, never DexScreener.
            if ticker in {"BTC","ETH","SOL","XRP","DOGE"} | equity_tickers:
                continue
            try:
                diagnostics["queries"] += 1
                response = self.session.get("https://api.dexscreener.com/latest/dex/search",
                    params={"q":ticker}, timeout=10,
                    headers={"User-Agent":"Mozilla/5.0 IndependentRadar/1.1"})
                response.raise_for_status()
                pairs = (response.json() or {}).get("pairs") or []
                matches = []
                for pair in pairs:
                    base, quote_token = pair.get("baseToken") or {}, pair.get("quoteToken") or {}
                    if str(base.get("symbol","")).upper() == ticker:
                        matched_token = base
                    elif str(quote_token.get("symbol","")).upper() == ticker:
                        matched_token = quote_token
                    else:
                        continue
                    liquidity=float((pair.get("liquidity") or {}).get("usd") or 0)
                    volume=float((pair.get("volume") or {}).get("h24") or 0)
                    if liquidity < 5000 or volume < 5000:
                        continue
                    from independent_radar.engine import score_pair
                    screening = score_pair(pair)
                    matches.append({"symbol":ticker,"name":matched_token.get("name") or ticker,
                        "chain":pair.get("chainId"),"contract":matched_token.get("address"),
                        "matched_side":"base" if matched_token is base else "quote",
                        "liquidity_usd":round(liquidity),"volume_24h_usd":round(volume),
                        "change_24h_pct":(pair.get("priceChange") or {}).get("h24"),
                        "score":screening["score"],"status":screening["status"],
                        "risk_flags":screening["risk_flags"],"url":pair.get("url")})
                diagnostics["matched_pairs"] += len(matches)
                results.extend(matches[:2])
            except Exception as exc:
                diagnostics["errors"].append(f"{ticker}:{type(exc).__name__}")
        self.last_token_hunt_diagnostics = diagnostics
        return results[:6]

    @staticmethod
    def _category(title):
        text = title.lower()
        if any(word in text for word in ("rug pull", "liquidity drain", "dump", "sell-off", "exploit", "hack", "crash")):
            return "RISK"
        if any(word in text for word in ("elon musk", "dogecoin", "ceo", "founder", "launch", "memecoin", "token")):
            return "INFLUENCER_OR_TOKEN"
        return "MARKET_NEWS"

    @staticmethod
    def _parse_published_datetime(published):
        if not published:
            return None
        try:
            parsed = parsedate_to_datetime(published)
        except (TypeError, ValueError, OverflowError):
            try:
                parsed = datetime.fromisoformat(published.replace("Z", "+00:00"))
            except (TypeError, ValueError, OverflowError):
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @classmethod
    def _published_is_fresh(cls, published):
        # Missing publication time is not evidence of freshness: exclude it.
        if not published:
            return False
        published_dt = cls._parse_published_datetime(published)
        if published_dt is None:
            return False
        age = (datetime.now(timezone.utc) - published_dt).total_seconds()
        return -2 * 3600 <= age <= MAX_AGE_HOURS * 3600

    def _parse_feed(self, content, source_hint=""):
        root = ET.fromstring(content)
        items = {}
        atom_ns = "{http://www.w3.org/2005/Atom}"
        nodes = root.findall(".//item") or root.findall(f".//{atom_ns}entry")
        for node in nodes:
            is_atom = node.tag.endswith("entry")
            if is_atom:
                title = _clean(node.findtext(f"{atom_ns}title"))
                link_node = node.find(f"{atom_ns}link")
                url = _clean((link_node.attrib.get("href") or link_node.text) if link_node is not None else "")
                guid = _clean(node.findtext(f"{atom_ns}id")) or url
                source = source_hint
                source_url = ""
                published = _clean(node.findtext(f"{atom_ns}published") or node.findtext(f"{atom_ns}updated"))
                description = _clean(node.findtext(f"{atom_ns}summary") or node.findtext(f"{atom_ns}content"))
            else:
                title = _clean(node.findtext("title"))
                url = _clean(node.findtext("link"))
                guid = _clean(node.findtext("guid")) or url
                source_node = node.find("source")
                source = _clean(source_node.text if source_node is not None else "") or source_hint
                source_url = _clean(source_node.attrib.get("url", "") if source_node is not None else "")
                published = _clean(node.findtext("pubDate"))
                description = _clean(node.findtext("description"))
            if not title or not url or not guid or not self._published_is_fresh(published):
                continue
            domain = _domain(source_url) or _domain(url)
            items[guid] = {
                "guid": guid,
                "title": title,
                "url": url,
                "source": source or domain or "RSS",
                "source_domain": domain,
                "source_tier": ("OFFICIAL_SOURCE" if _is_trusted(domain) else
                                ("TRUSTED_MEDIA" if any(domain == host or domain.endswith("." + host) for host in TRUSTED_MEDIA)
                                 else "UNVERIFIED_SOURCE")),
                "published_at": published,
                "category": self._category(title),
                "description": description,
            }
        return items

    def fetch(self, limit_per_query=12):
        items = {}
        errors = []
        source_stats = {"google_news_queries_ok": 0, "google_news_items": 0,
                        "fallback_feeds_ok": 0, "fallback_items": 0}
        headers = {"User-Agent": "Mozilla/5.0 (compatible; IndependentRadar/1.1; +https://news.google.com/)"}

        # Google News is queried in English; Persian translation happens after discovery.
        for query in QUERIES:
            try:
                response = self.session.get(
                    GOOGLE_NEWS,
                    params={"q": query, "hl": "en-US", "gl": "DE", "ceid": "DE:en"},
                    timeout=12,
                    headers=headers,
                )
                response.raise_for_status()
                parsed = self._parse_feed(response.content, "Google News")
                source_stats["google_news_queries_ok"] += 1
                source_stats["google_news_items"] += len(parsed)
                items.update(parsed)
            except Exception as exc:
                errors.append("Google News: " + type(exc).__name__)

        # Independent RSS sources provide resilience when Google News returns an empty feed.
        for source_name, feed_url in FALLBACK_FEEDS:
            try:
                response = self.session.get(feed_url, timeout=20, headers=headers)
                response.raise_for_status()
                parsed = self._parse_feed(response.content, source_name)
                source_stats["fallback_feeds_ok"] += 1
                source_stats["fallback_items"] += len(parsed)
                items.update(parsed)
            except Exception as exc:
                errors.append(source_name + ": " + type(exc).__name__)

        def sort_key(item):
            published = self._parse_published_datetime(item["published_at"])
            return published.timestamp() if published else 0

        result = sorted(items.values(), key=sort_key, reverse=True)
        # Reject educational/general explainers before they consume the ranking window.
        result = [item for item in result if not self._is_low_value_content(item["title"], item.get("description", ""))]
        # Merge near-identical stories across feeds so one event creates one alert.
        deduped = []
        for item in result:
            tokens = set(re.findall(r"[a-z0-9]{3,}", item["title"].lower()))
            duplicate = None
            for existing in deduped:
                other = set(re.findall(r"[a-z0-9]{3,}", existing["title"].lower()))
                union = tokens | other
                overlap = len(tokens & other) / len(union) if union else 0
                ratio = SequenceMatcher(None, item["title"].lower(), existing["title"].lower()).ratio()
                if overlap >= 0.72 or ratio >= 0.86:
                    duplicate = existing
                    break
            if duplicate:
                duplicate.setdefault("corroborating_sources", set()).add(item.get("source_domain") or item["source"])
                duplicate["corroborating_sources"].add(duplicate.get("source_domain") or duplicate["source"])
            else:
                item["corroborating_sources"] = {item.get("source_domain") or item["source"]}
                deduped.append(item)
        result = deduped
        self.last_fetch_diagnostics = {
            **source_stats,
            "google_news_queries_total": len(QUERIES),
            "fallback_feeds_total": len(FALLBACK_FEEDS),
            "unique_fresh_items": len(result),
            "freshness_window_hours": MAX_AGE_HOURS,
            "errors": errors[:8],
        }
        return result

    def scan_and_notify(self, send_alerts=False, limit=12):
        found = self.fetch()
        new_items, sent, analyzed = 0, 0, []
        diagnostics = getattr(self, "last_fetch_diagnostics", {})
        errors = list(diagnostics.get("errors", []))
        if not found:
            errors.append(
                "RSS summary: Google News {}/10 queries, {} items; fallback feeds {}/{}, {} items.".format(
                    diagnostics.get("google_news_queries_ok", 0), diagnostics.get("google_news_items", 0),
                    diagnostics.get("fallback_feeds_ok", 0), diagnostics.get("fallback_feeds_total", len(FALLBACK_FEEDS)),
                    diagnostics.get("fallback_items", 0),
                )
            )
        token = os.getenv("INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN", "").strip()
        chat = os.getenv("INDEPENDENT_RADAR_TELEGRAM_CHAT_ID", "").strip()
        market_cache = {}
        filtered_out = 0
        # Rank by materiality first, then confidence and recency; do not let fresh noise
        # crowd out a market-moving event before analysis.
        ranked = []
        for candidate in found:
            if self._is_low_value_content(candidate["title"], candidate.get("description", "")):
                filtered_out += 1
                continue
            candidate_sources = sorted(candidate.get("corroborating_sources") or {candidate["source"]})
            candidate_analysis = analyze_news(candidate["title"], candidate.get("description", ""),
                                              candidate.get("source_domain", ""), candidate_sources)
            ranked.append((candidate, candidate_sources, candidate_analysis))
        priority_rank = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1}
        ranked.sort(key=lambda row: (
            priority_rank.get(row[2]["priority"], 0), row[2]["impact_score"],
            row[2]["confidence_score"], self._parse_published_datetime(row[0].get("published_at")).timestamp()
            if self._parse_published_datetime(row[0].get("published_at")) else 0
        ), reverse=True)
        for item, corroborating, analysis in ranked[:max(1, min(limit, 40))]:
            event_payload = "|".join((analysis["event_type"], ",".join(sorted(analysis["affected_assets"])),
                " ".join(sorted(set(re.findall(r"[a-z0-9]{3,}", item["title"].lower())) -
                    {"the","and","for","with","from","that","this","says","said","after","over","into","its"}))))
            event_key = sha1(event_payload.encode("utf-8")).hexdigest()
            reactions = {}
            for asset in analysis["affected_assets"][:4]:
                if asset not in market_cache:
                    market_cache[asset] = fetch_market_reaction(self.session, asset)
                reactions[asset] = market_cache[asset]
            available = {k: v for k, v in reactions.items() if v.get("status") == "AVAILABLE"}
            if available:
                analysis["market_confirmation"] = "OBSERVED_NOT_CAUSAL"
                analysis["market_reaction_fa"] = "تغییر تقریبی یک‌ساعته: " + "، ".join(
                    f"{k} {v['change_approx_1h_pct']:+.2f}%" for k, v in available.items()
                ) + "؛ هم‌زمانی، رابطه علّی را ثابت نمی‌کند."
            with sqlite3.connect(self.db_path, timeout=20) as db:
                prior_event = db.execute("""SELECT guid,alerted_at FROM news_items
                    WHERE event_key=? AND event_key IS NOT NULL
                    ORDER BY CASE WHEN alerted_at IS NOT NULL THEN 0 ELSE 1 END, first_seen_at LIMIT 1""",
                    (event_key,)).fetchone()
                exists = db.execute("SELECT guid FROM news_items WHERE guid=?", (item["guid"],)).fetchone()
                duplicate_event = bool(prior_event and prior_event[0] != item["guid"])
                if not exists and not prior_event:
                    new_items += 1
                title_fa = self._translate(item["title"])
                summary_fa = self._translate(item["description"][:900]) if item["description"] else "خلاصه مستقل در خوراک خبری موجود نیست."
                if not title_fa or (item.get("description") and not summary_fa):
                    errors.append("ترجمه فارسی ناموفق؛ خبر برای جلوگیری از ارسال متن انگلیسی کنار گذاشته شد.")
                    continue
                tickers = self._extract_tickers(item["title"], item.get("description", ""))
                token_hunt = self._hunt_news_tokens(tickers)
                for hunt_error in getattr(self, "last_token_hunt_diagnostics", {}).get("errors", []):
                    errors.append("DexScreener token hunt: " + hunt_error)
                direction = analysis["direction"]
                signal_fa = ("صعودیِ پژوهشی" if direction in ("POSITIVE", "RISK_ON") else
                             ("نزولی/هشدار ریسک" if direction in ("NEGATIVE", "RISK_OFF") else "خنثی یا بدون سیگنال"))
                if not analysis["affected_assets"] and not token_hunt:
                    signal_fa = "بدون سیگنال؛ دارایی مرتبط با اطمینان کافی شناسایی نشد"
                db.execute("""INSERT OR IGNORE INTO news_items(
                    guid,title,title_fa,summary_fa,url,source,source_domain,source_tier,
                    published_at,category,first_seen_at,event_key,event_type,priority,
                    impact_score,confidence_score,direction,affected_assets_json,analysis_fa,market_reaction_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (item["guid"], item["title"], title_fa, summary_fa, item["url"], item["source"],
                     item["source_domain"], item["source_tier"], item["published_at"], item["category"], _utc(),
                     event_key, analysis["event_type"], analysis["priority"], analysis["impact_score"],
                     analysis["confidence_score"], analysis["direction"], json.dumps(analysis["affected_assets"]),
                     analysis["analysis_fa"], json.dumps(reactions)))
                db.execute("""UPDATE news_items SET event_key=?,event_type=?,priority=?,impact_score=?,
                    confidence_score=?,direction=?,affected_assets_json=?,analysis_fa=?,market_reaction_json=?,
                    bull_case_fa=?,bear_case_fa=?,market_reaction_fa=?,corroborating_sources_json=?,source_quality=?,event_label_fa=? WHERE guid=?""",
                    (event_key, analysis["event_type"], analysis["priority"], analysis["impact_score"],
                     analysis["confidence_score"], analysis["direction"], json.dumps(analysis["affected_assets"]),
                     analysis["analysis_fa"], json.dumps(reactions), analysis.get("bull_case_fa"),
                     analysis.get("bear_case_fa"), analysis.get("market_reaction_fa"), json.dumps(corroborating),
                     analysis.get("source_quality"), analysis.get("event_label_fa"), item["guid"]))
            analyzed.append({
                "guid": item["guid"], "title": item["title"], "title_fa": title_fa, "summary_fa": summary_fa, "source": item["source"],
                "source_domain": item["source_domain"], "url": item["url"], "published_at": item["published_at"],
                **analysis, "market_reactions": reactions, "corroborating_sources": corroborating,
                "signal_fa": signal_fa, "news_token_candidates": token_hunt,
            })
            # Telegram delivery is centralized in the cycle digest orchestrator.

        return {
            "found": len(found), "new": new_items, "sent": sent, "analyzed": analyzed,
            "high_priority": sum(x["priority"] in ("HIGH", "CRITICAL") for x in analyzed),
            "medium_priority": sum(x["priority"] == "MEDIUM" for x in analyzed),
            "filtered_out": filtered_out,
            "token_hunt": getattr(self, "last_token_hunt_diagnostics", {"queries": 0, "matched_pairs": 0, "errors": []}),
            "errors": errors[:8], "sources": diagnostics,
        }


    def get_pending_digest_analysis(self, limit=20):
        with sqlite3.connect(self.db_path, timeout=20) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT guid,title,title_fa,summary_fa,source,url,published_at,event_type,
                priority,impact_score,confidence_score,direction,affected_assets_json,analysis_fa,
                market_reaction_json,bull_case_fa,bear_case_fa,market_reaction_fa,
                corroborating_sources_json,source_quality,event_label_fa FROM news_items WHERE alerted_at IS NULL
                AND (event_key IS NULL OR NOT EXISTS (
                    SELECT 1 FROM news_items sent WHERE sent.event_key=news_items.event_key AND sent.alerted_at IS NOT NULL))
                AND guid IN (SELECT MIN(p.guid) FROM news_items p WHERE p.alerted_at IS NULL
                    GROUP BY COALESCE(p.event_key,p.guid))
                ORDER BY published_at DESC LIMIT ?""", (max(1,min(limit,40)),)).fetchall()
        result=[]
        for row in rows:
            item=dict(row)
            try: item["affected_assets"]=json.loads(item.get("affected_assets_json") or "[]")
            except (TypeError,ValueError): item["affected_assets"]=[]
            item["event_label_fa"]=item.get("event_label_fa") or {"MONETARY_POLICY":"سیاست پولی","INFLATION":"تورم","EMPLOYMENT":"اشتغال",
                "ETF_FLOWS":"جریان ETF","CRYPTO_REGULATION":"مقررات رمزارز","SECURITY_INCIDENT":"رخداد امنیتی",
                "BANKRUPTCY":"ورشکستگی/نکول","EARNINGS":"گزارش درآمد","M_AND_A":"ادغام و تملک",
                "GEOPOLITICS_TRADE":"ژئوپلیتیک و تجارت","ENERGY_SUPPLY":"عرضه انرژی",
                "MARKET_COMMENTARY":"اظهارنظر بازار","CRYPTO_ADOPTION":"پذیرش رمزارز","GENERAL":"خبر عمومی"
                }.get(item.get("event_type"),"رویداد بازار")
            item["market_reaction_fa"]=item.get("market_reaction_fa") or "واکنش قیمت معتبر موجود نیست"
            try: item["corroborating_sources"]=json.loads(item.get("corroborating_sources_json") or "[]")
            except (TypeError,ValueError): item["corroborating_sources"]=[]
            result.append(item)
        return result

    def mark_digest_alerted(self, guids):
        values=sorted({str(g) for g in (guids or []) if g})
        if not values: return 0
        with sqlite3.connect(self.db_path,timeout=20) as db:
            db.executemany("UPDATE news_items SET alerted_at=? WHERE guid=? AND alerted_at IS NULL",
                           [(_utc(),g) for g in values])
        return len(values)

    def get_recent_analysis(self, limit=20):
        with sqlite3.connect(self.db_path, timeout=20) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT title_fa,summary_fa,source,url,published_at,event_type,
                priority,impact_score,confidence_score,direction,affected_assets_json,analysis_fa,
                market_reaction_json FROM news_items ORDER BY published_at DESC LIMIT ?""",
                (max(1, min(limit, 50)),)).fetchall()
        return [dict(row) for row in rows]

    def send_sample(self):
        token = os.getenv("INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN", "").strip()
        chat = os.getenv("INDEPENDENT_RADAR_TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat:
            return {"status": "NOT_CONFIGURED"}
        message = (
            "🧪 <b>نمونه آزمایشی هشدار فارسی · Independent Radar</b>\n"
            "نوع: 🔎 خبر شخصیت اثرگذار / توکن\n"
            "عنوان نمونه: «ادعای معرفی یک توکن جدید توسط یک چهره مشهور»\n"
            "وضعیت خبر: <b>تأییدنشده — صرفاً نمونه نمایشی</b>\n"
            "ارزیابی: تا زمان انتشار اطلاعیه از حساب یا وب‌سایت رسمی، این خبر مبنای تصمیم معاملاتی نیست.\n"
            "منبع: نمونه ساختگی برای آزمایش قالب پیام؛ خبر واقعی نیست.\n"
            "اقدام رادار: پایش منبع رسمی، تطبیق قرارداد و بررسی نقدینگی.\n"
            "NO_TRADE · هیچ سفارش معاملاتی ارسال نمی‌شود."
        )
        try:
            response = self.session.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat, "text": message, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=15,
            )
            response.raise_for_status()
            payload = response.json()
            return {"status": "SENT", "message_id": (payload.get("result") or {}).get("message_id")} if payload.get("ok") else {"status": "FAILED", "reason": "API_REJECTED"}
        except Exception as exc:
            return {"status": "FAILED", "reason": type(exc).__name__}
