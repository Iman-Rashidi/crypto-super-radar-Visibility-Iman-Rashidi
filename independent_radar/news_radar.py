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
                timeout=10,
            )
            response.raise_for_status()
            payload = response.json()
            translated = "".join(part[0] for part in (payload[0] or []) if part and part[0])
            return translated or text
        except Exception:
            return text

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
        if not published:
            return True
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
                duplicate.setdefault("corroborating_sources", set()).add(item["source"])
                duplicate["corroborating_sources"].add(duplicate["source"])
            else:
                item["corroborating_sources"] = {item["source"]}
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

    def scan_and_notify(self, send_alerts=True, limit=12):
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
        for item in found[:max(1, min(limit, 40))]:
            corroborating = sorted(item.get("corroborating_sources") or {item["source"]})
            analysis = analyze_news(item["title"], item.get("description", ""), item.get("source_domain", ""), corroborating)
            event_key = sha1(re.sub(r"[^a-z0-9]+", " ", item["title"].lower()).strip().encode("utf-8")).hexdigest()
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
                prior_event = db.execute("SELECT alerted_at FROM news_items WHERE event_key=? AND event_key IS NOT NULL LIMIT 1", (event_key,)).fetchone()
                exists = db.execute("SELECT guid FROM news_items WHERE guid=?", (item["guid"],)).fetchone()
                if not exists and not prior_event:
                    new_items += 1
                title_fa = self._translate(item["title"])
                summary_fa = self._translate(item["description"][:900]) if item["description"] else "خلاصه مستقل در خوراک خبری موجود نیست."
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
                    confidence_score=?,direction=?,affected_assets_json=?,analysis_fa=?,market_reaction_json=? WHERE guid=?""",
                    (event_key, analysis["event_type"], analysis["priority"], analysis["impact_score"],
                     analysis["confidence_score"], analysis["direction"], json.dumps(analysis["affected_assets"]),
                     analysis["analysis_fa"], json.dumps(reactions), item["guid"]))
            analyzed.append({
                "title_fa": title_fa, "summary_fa": summary_fa, "source": item["source"],
                "source_domain": item["source_domain"], "url": item["url"], "published_at": item["published_at"],
                **analysis, "market_reactions": reactions, "corroborating_sources": corroborating,
            })
            if not send_alerts or not token or not chat or analysis["priority"] == "LOW":
                continue
            if prior_event and prior_event[0]:
                continue
            try:
                esc = lambda value: html.escape(str(value or "—"), quote=True)
                assets = ", ".join(analysis["affected_assets"]) or "دارایی مشخصی شناسایی نشد"
                message = (
                    f"🌍 <b>INDEPENDENT RADAR · تحلیلگر رویداد بازار</b>\n"
                    f"<b>{esc(title_fa)}</b>\n\n"
                    f"اولویت: <b>{analysis['priority']}</b> · نوع رویداد: {esc(analysis['event_label_fa'])}\n"
                    f"بازار/دارایی‌های در معرض اثر: {esc(assets)}\n"
                    f"جهت احتمالی: <b>{esc(analysis['direction'])}</b>\n"
                    f"شدت اثر: <b>{analysis['impact_score']}/100</b> · اطمینان: <b>{analysis['confidence_score']}/100</b>\n"
                    f"اعتبار منبع: {analysis['source_quality']}/100 · منابع هم‌پوشان: {esc(', '.join(corroborating[:5]))}\n\n"
                    f"<b>تحلیل:</b> {esc(analysis['analysis_fa'])}\n"
                    f"<b>سناریوی مثبت:</b> {esc(analysis['bull_case_fa'])}\n"
                    f"<b>سناریوی منفی:</b> {esc(analysis['bear_case_fa'])}\n"
                    f"<b>واکنش قیمت:</b> {esc(analysis['market_reaction_fa'])}\n"
                    f"خلاصه خبر: {esc(summary_fa)}\n"
                    f"منبع: {esc(item['source'])} · {esc(item['source_tier'])}\n"
                    f"زمان: {esc(item['published_at'])}\n"
                    f"<a href=\"{esc(item['url'])}\">متن منبع</a>\n"
                    "نتیجه: تحلیل پژوهشی؛ بدون توصیه شخصی و بدون سفارش خودکار. NO_TRADE."
                )
                response = self.session.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat, "text": message, "parse_mode": "HTML", "disable_web_page_preview": True},
                    timeout=15,
                )
                response.raise_for_status()
                payload = response.json()
                if not payload.get("ok"):
                    raise RuntimeError("Telegram API rejected message")
                with sqlite3.connect(self.db_path, timeout=20) as db:
                    db.execute("UPDATE news_items SET alerted_at=? WHERE guid=?", (_utc(), item["guid"]))
                sent += 1
            except Exception as exc:
                errors.append("Telegram: " + type(exc).__name__)
        return {
            "found": len(found), "new": new_items, "sent": sent, "analyzed": analyzed,
            "high_priority": sum(x["priority"] in ("HIGH", "CRITICAL") for x in analyzed),
            "medium_priority": sum(x["priority"] == "MEDIUM" for x in analyzed),
            "errors": errors[:8], "sources": diagnostics,
        }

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
