"""Persian crypto news radar. RSS discovery is not treated as proof of official endorsement."""
from __future__ import annotations

import html
import os
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

import requests

GOOGLE_NEWS = "https://news.google.com/rss/search"
FALLBACK_FEEDS = (
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("The Block", "https://www.theblock.co/rss.xml"),
    ("Decrypt", "https://decrypt.co/feed"),
    ("CryptoSlate", "https://cryptoslate.com/feed/"),
    ("Ethereum Foundation", "https://blog.ethereum.org/en/feed.xml"),
)
QUERIES = (
    '"Elon Musk" (Dogecoin OR crypto OR token)',
    '(crypto token OR memecoin) (launch OR announcement) CEO',
    'crypto exchange token listing announcement',
    'cryptocurrency (rug pull OR liquidity drain OR dump)',
    'crypto project official partnership token announcement',
)
TRUSTED_DOMAINS = ("sec.gov", "blog.ethereum.org", "binance.com", "coinbase.com", "blog.kraken.com")
MAX_AGE_HOURS = 24


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _clean(value):
    return " ".join(html.unescape(str(value or "")).split())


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
                alerted_at TEXT)""")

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
                "source_tier": "OFFICIAL_SOURCE" if _is_trusted(domain) else "MEDIA_OR_UNVERIFIED",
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
        self.last_fetch_diagnostics = {
            **source_stats,
            "google_news_queries_total": len(QUERIES),
            "fallback_feeds_total": len(FALLBACK_FEEDS),
            "unique_fresh_items": len(result),
            "freshness_window_hours": MAX_AGE_HOURS,
            "errors": errors[:8],
        }
        return result

    def scan_and_notify(self, send_alerts=True, limit=5):
        found = self.fetch()
        new_items, sent = 0, 0
        diagnostics = getattr(self, "last_fetch_diagnostics", {})
        errors = list(diagnostics.get("errors", []))
        if not found:
            errors.append(
                "RSS summary: Google News {}/5 queries, {} items; fallback feeds {}/2, {} items.".format(
                    diagnostics.get("google_news_queries_ok", 0),
                    diagnostics.get("google_news_items", 0),
                    diagnostics.get("fallback_feeds_ok", 0),
                    diagnostics.get("fallback_items", 0),
                )
            )
        token = os.getenv("INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN", "").strip()
        chat = os.getenv("INDEPENDENT_RADAR_TELEGRAM_CHAT_ID", "").strip()
        for item in found[:max(1, min(limit, 60))]:
            with sqlite3.connect(self.db_path, timeout=20) as db:
                exists = db.execute("SELECT alerted_at FROM news_items WHERE guid=?", (item["guid"],)).fetchone()
                if exists and exists[0]:
                    continue
                if not exists:
                    new_items += 1
                title_fa = self._translate(item["title"])
                summary_fa = self._translate(item["description"][:700]) if item["description"] else "خلاصه مستقل در خوراک خبری موجود نیست."
                db.execute("""INSERT OR IGNORE INTO news_items(
                    guid,title,title_fa,summary_fa,url,source,source_domain,source_tier,
                    published_at,category,first_seen_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (item["guid"], item["title"], title_fa, summary_fa, item["url"], item["source"],
                     item["source_domain"], item["source_tier"], item["published_at"], item["category"], _utc()))
            if not send_alerts or not token or not chat:
                continue
            try:
                tier_fa = "منبع رسمیِ شناسایی‌شده؛ بازبینی لینک لازم است" if item["source_tier"] == "OFFICIAL_SOURCE" else "رسانه‌ای/تأییدنشده؛ تأیید رسمی نشده"
                category_fa = {"RISK": "⚠️ ریسک/دامپ", "INFLUENCER_OR_TOKEN": "🔎 شخصیت اثرگذار/توکن", "MARKET_NEWS": "📰 خبر بازار"}.get(item["category"], "📰 خبر")
                esc = lambda value: html.escape(str(value or "—"), quote=True)
                message = (
                    f"🇮🇷 <b>رادار اخبار کریپتو · {category_fa}</b>\n"
                    f"<b>{esc(title_fa)}</b>\n\n"
                    f"خلاصه: {esc(summary_fa)}\n"
                    f"منبع: {esc(item['source'])} · {tier_fa}\n"
                    f"زمان انتشار: {esc(item['published_at'])}\n"
                    f"لینک منبع: {esc(item['url'])}\n"
                    "⚠️ خبر به‌تنهایی سیگنال خرید نیست. ادعای حمایت افراد مشهور باید از منبع رسمی تأیید شود. NO_TRADE."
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
        diagnostics = getattr(self, "last_fetch_diagnostics", {})
        return {
            "found": len(found), "new": new_items, "sent": sent,
            "errors": errors[:8], "sources": diagnostics,
        }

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
