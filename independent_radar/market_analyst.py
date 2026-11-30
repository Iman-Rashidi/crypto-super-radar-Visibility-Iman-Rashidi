"""Explainable market-moving news analysis for the independent research radar."""
from __future__ import annotations
import html
import re
from difflib import SequenceMatcher
from urllib.parse import quote

MARKET_TICKERS = {
    "BTC": "BTC-USD", "ETH": "ETH-USD", "SOL": "SOL-USD", "XRP": "XRP-USD", "DOGE": "DOGE-USD",
    "NASDAQ": "^IXIC", "S&P 500": "^GSPC", "DAX": "^GDAXI",
    "GOLD": "GC=F", "OIL": "CL=F", "USD": "DX-Y.NYB", "EUR/USD": "EURUSD=X",
    "NVDA": "NVDA", "AAPL": "AAPL", "MSFT": "MSFT", "AMZN": "AMZN",
    "GOOGL": "GOOGL", "META": "META", "TSLA": "TSLA", "COIN": "COIN",
    "MSTR": "MSTR", "AVGO": "AVGO", "AMD": "AMD", "NFLX": "NFLX",
    "JPM": "JPM", "BAC": "BAC", "WMT": "WMT", "ORCL": "ORCL",
}
COMPANY_TICKERS = {
    "nvidia": "NVDA", "apple": "AAPL", "microsoft": "MSFT",
    "amazon": "AMZN", "alphabet": "GOOGL", "google": "GOOGL",
    "meta platforms": "META", "facebook": "META", "tesla": "TSLA",
    "coinbase": "COIN", "microstrategy": "MSTR", "strategy inc": "MSTR",
    "broadcom": "AVGO", "advanced micro devices": "AMD", "amd": "AMD",
    "netflix": "NFLX", "jpmorgan": "JPM", "bank of america": "BAC",
    "walmart": "WMT", "oracle": "ORCL",
}
OFFICIAL_DOMAINS = (
    "federalreserve.gov", "ecb.europa.eu", "sec.gov", "bls.gov", "bea.gov",
    "cftc.gov", "treasury.gov", "eurostat.ec.europa.eu", "ethereum.org",
    "blog.ethereum.org", "binance.com", "coinbase.com",
)
TRUSTED_MEDIA = (
    "reuters.com", "bloomberg.com", "ft.com", "wsj.com", "coindesk.com",
    "cointelegraph.com", "theblock.co", "decrypt.co", "cryptoslate.com",
)
RULES = (
    ("MONETARY_POLICY", ("federal reserve", "fed rate", "interest rate", "rate hike", "rate cut", "hawkish", "dovish", "ecb rate", "monetary policy", "fomc"), 82, "رویداد سیاست پولی بانک مرکزی"),
    ("INFLATION", ("cpi", "consumer price index", "inflation", "pce price", "producer price", "ppi", "core prices"), 78, "انتشار داده تورم"),
    ("EMPLOYMENT", ("nonfarm payroll", "jobs report", "unemployment rate", "jobless claims", "employment report", "payrolls"), 70, "داده اشتغال و وضعیت بازار کار"),
    ("ETF_FLOWS", ("spot bitcoin etf", "bitcoin etf", "ether etf", "etf inflow", "etf outflow", "fund inflow", "fund outflow"), 76, "جریان سرمایه یا تصمیم صندوق قابل معامله"),
    ("CRYPTO_REGULATION", ("sec approves", "sec rejects", "crypto regulation", "crypto ban", "crypto lawsuit", "cftc", "clarity act", "digital asset legislation"), 66, "تصمیم یا تحول نظارتی مرتبط با دارایی دیجیتال"),
    ("SECURITY_INCIDENT", ("hack", "exploit", "bridge attack", "protocol attack", "rug pull", "stolen", "drained", "security breach"), 72, "رخداد امنیتی یا تخلیه نقدینگی"),
    ("BANKRUPTCY", ("bankruptcy", "insolvency", "chapter 11", "liquidation", "default"), 80, "ورشکستگی، نکول یا بحران نقدینگی"),
    ("EARNINGS", ("earnings beat", "earnings miss", "quarterly results", "profit warning", "revenue guidance", "cuts guidance", "raises guidance"), 62, "گزارش درآمد یا راهنمای مالی شرکت"),
    ("M_AND_A", ("acquisition", "merger", "takeover", "buyout", "acquires"), 60, "ادغام، تملک یا خرید شرکت"),
    ("GEOPOLITICS_TRADE", ("new sanctions", "sanctions imposed", "sanctions announced", "sanctions lifted", "tariff", "trade war", "military escalation", "geopolitical", "war breaks out", "export ban"), 68, "ریسک ژئوپلیتیک، تحریم یا تجارت"),
    ("ENERGY_SUPPLY", ("opec", "oil production cut", "oil supply", "crude inventory", "natural gas supply", "pipeline disruption"), 58, "شوک عرضه انرژی و کالا"),
    ("MARKET_COMMENTARY", ("bitcoin has probably bottomed", "ceo says bitcoin", "bitcoin bottomed", "market outlook", "analyst says bitcoin"), 52, "اظهارنظر یا ارزیابی اثرگذار درباره روند بازار"),
    ("CRYPTO_ADOPTION", ("institutional adoption", "corporate bitcoin", "bitcoin reserve", "crypto partnership", "token listing", "exchange listing"), 48, "پذیرش نهادی یا رویداد پروژه/صرافی"),
)

def _plain(value):
    value = re.sub(r"<[^>]+>", " ", html.unescape(str(value or "")))
    return re.sub(r"\s+", " ", value).strip()

def source_quality(domain, corroborating_sources=None):
    domain = (domain or "").lower().removeprefix("www.")
    if any(domain == d or domain.endswith("." + d) for d in OFFICIAL_DOMAINS):
        base = 92
    elif any(domain == d or domain.endswith("." + d) for d in TRUSTED_MEDIA):
        base = 72
    else:
        base = 42
    # The primary publisher is not independent corroboration; count distinct
    # additional domains only, never repeated feed labels for the same outlet.
    domains = {str(value).lower().removeprefix("www.") for value in (corroborating_sources or []) if value}
    domains.add(domain)
    independent_count = max(0, len(domains) - 1)
    return min(98, base + min(18, 6 * independent_count))

def analyze_news(title, description="", source_domain="", corroborating_sources=None):
    raw_text = _plain(title) + " " + _plain(description)
    text = raw_text.lower()
    matched = [rule for rule in RULES if any(word in text for word in rule[1])]
    if matched:
        event_type, words, base_score, label = max(matched, key=lambda rule: rule[2])
    else:
        event_type, base_score, label = "GENERAL", 15, "خبر عمومی؛ اثر قیمتی مشخص شناسایی نشد"

    assets, direction = [], "MIXED"
    rationale = "از متن خبر، رابطه مستقیم و قابل اتکایی با یک دارایی مشخص استخراج نشد."
    if event_type == "MONETARY_POLICY":
        assets = ["BTC", "ETH", "NASDAQ", "S&P 500", "GOLD", "USD"]
        if any(w in text for w in ("rate hike", "hawkish", "higher for longer", "higher interest rates for longer",
            "higher rates for longer", "rates higher for longer", "interest rates remain high for longer", "raises rates")):
            direction, rationale = "RISK_OFF", "سیاست پولی انقباضی معمولاً هزینه سرمایه را بالا می‌برد و بر دارایی‌های ریسکی فشار می‌آورد."
        elif any(w in text for w in ("rate cut", "dovish", "cuts rates", "easing")):
            direction, rationale = "RISK_ON", "سیاست پولی انبساطی می‌تواند هزینه سرمایه را کاهش دهد و از دارایی‌های ریسکی حمایت کند."
    elif event_type == "INFLATION":
        assets = ["BTC", "NASDAQ", "S&P 500", "GOLD", "USD"]
        if any(w in text for w in ("hotter than expected", "higher than expected", "accelerates", "rises")):
            direction, rationale = "RISK_OFF", "تورم بالاتر می‌تواند انتظارات نرخ بهره را انقباضی‌تر کند."
        elif any(w in text for w in ("cooler than expected", "lower than expected", "slows", "eases")):
            direction, rationale = "RISK_ON", "کاهش فشار تورمی می‌تواند احتمال سیاست پولی انبساطی‌تر را تقویت کند."
    elif event_type == "EMPLOYMENT":
        assets = ["NASDAQ", "S&P 500", "USD", "GOLD", "BTC"]
        direction, rationale = "MIXED", "داده اشتغال هم‌زمان بر رشد اقتصادی و انتظارات نرخ بهره اثر می‌گذارد؛ جهت نهایی به اختلاف با پیش‌بینی بازار وابسته است."
    elif event_type == "ETF_FLOWS":
        assets = ["BTC"] if "bitcoin" in text else ["ETH"]
        if any(w in text for w in ("outflow", "rejection", "rejects", "denies")):
            direction, rationale = "NEGATIVE", "خروج سرمایه یا رد درخواست می‌تواند فشار عرضه یا کاهش تقاضای نهادی ایجاد کند."
        elif any(w in text for w in ("inflow", "approval", "approves", "approved")):
            direction, rationale = "POSITIVE", "ورود سرمایه یا تأیید محصول می‌تواند دسترسی و تقاضای نهادی را افزایش دهد."
    elif event_type == "CRYPTO_REGULATION":
        assets = ["BTC", "ETH"]
        if any(w in text for w in ("ban", "rejects", "lawsuit", "enforcement", "crackdown", "penalty")):
            direction, rationale = "NEGATIVE", "اقدام محدودکننده یا اجرایی می‌تواند ریسک حقوقی و هزینه فعالیت را افزایش دهد."
        elif any(w in text for w in ("approves", "approval", "clarity", "framework", "legalizes")):
            direction, rationale = "POSITIVE", "شفافیت یا مجوز روشن می‌تواند عدم‌قطعیت حقوقی را کاهش دهد."
    elif event_type == "SECURITY_INCIDENT":
        assets = ["BTC", "ETH"]
        direction, rationale = "NEGATIVE", "رخداد امنیتی معمولاً ریسک طرف مقابل و فشار فروش دارایی یا پروتکل هدف را افزایش می‌دهد؛ اثر کل بازار ممکن است محدود باشد."
    elif event_type == "BANKRUPTCY":
        assets = ["BTC", "ETH", "NASDAQ", "S&P 500", "GOLD"]
        direction, rationale = "RISK_OFF", "ورشکستگی یا نکول می‌تواند ریسک سرایت و کاهش تمایل به دارایی‌های پرریسک را افزایش دهد."
    elif event_type == "EARNINGS":
        assets = ["NASDAQ", "S&P 500"]
        if any(w in text for w in ("beat expectations", "beats estimates", "earnings beat", "above expectations", "raises guidance", "raised guidance")):
            direction, rationale = "POSITIVE", "نتیجه بهتر از انتظار یا افزایش راهنمای مالی می‌تواند از سهام ناشر حمایت کند؛ پایداری اثر به کیفیت درآمد و واکنش بازار وابسته است."
        elif any(w in text for w in ("miss expectations", "misses estimates", "earnings miss", "below expectations", "cuts guidance", "cut guidance", "profit warning")):
            direction, rationale = "NEGATIVE", "نتیجه ضعیف‌تر از انتظار یا کاهش راهنمای مالی می‌تواند بر سهام ناشر فشار وارد کند؛ شدت اثر به میزان انحراف و انتظارات قبلی بستگی دارد."
        else:
            direction, rationale = "MIXED", "بدون مقایسه روشن با انتظارات یا راهنمای مالی، جهت اثر گزارش درآمد قابل تعیین نیست."
    elif event_type == "M_AND_A":
        assets = ["NASDAQ", "S&P 500"]
        direction, rationale = "MIXED", "اثر ادغام و تملک به قیمت معامله، تأمین مالی، نهاد هدف و واکنش سهامداران بستگی دارد؛ جهت شاخص کل از تیتر به‌تنهایی قابل تعیین نیست."
    elif event_type == "GEOPOLITICS_TRADE":
        assets = ["GOLD", "OIL", "USD", "NASDAQ", "S&P 500", "BTC"]
        direction, rationale = "RISK_OFF", "افزایش ریسک ژئوپلیتیک یا تجاری می‌تواند نوسان و تقاضای دارایی‌های امن را بالا ببرد؛ اثر بر نفت وابسته به عرضه است."
    elif event_type == "ENERGY_SUPPLY":
        assets = ["OIL", "GOLD", "USD", "S&P 500"]
        rationale = "شوک عرضه می‌تواند قیمت انرژی را بالا ببرد، اما اثر آن بر سهام به تورم و تقاضا وابسته است."
    elif event_type == "MARKET_COMMENTARY":
        assets = ["BTC"] if "bitcoin" in text else []
        direction, rationale = "MIXED", "این خبر بازتاب دیدگاه یک مدیر یا تحلیلگر درباره بازار است، نه رویداد بنیادی قطعی؛ برای تبدیل آن به سیگنال باید حجم و رفتار قیمت تأییدکننده باشد."
    elif event_type == "CRYPTO_ADOPTION":
        assets = ["BTC", "ETH"]
        direction, rationale = "POSITIVE", "پذیرش یا دسترسی تازه می‌تواند تقاضا را تقویت کند؛ اندازه اثر به اعتبار اعلامیه و مقیاس رویداد وابسته است."

    # Map explicitly named listed issuers and unambiguous cashtags to their equity.
    # This supplements index-level exposure; it does not infer a stock from generic words.
    for company, ticker in COMPANY_TICKERS.items():
        if re.search(r"\b" + re.escape(company) + r"\b", text):
            assets.append(ticker)
    for ticker in MARKET_TICKERS:
        if ticker in {"BTC", "ETH", "SOL", "XRP", "DOGE"}:
            continue
        cashtag = re.search(r"\$" + re.escape(ticker) + r"\b", raw_text)
        uppercase_symbol = re.search(r"(?<![A-Za-z0-9])" + re.escape(ticker) + r"(?![A-Za-z0-9])", raw_text)
        if cashtag or uppercase_symbol:
            assets.append(ticker)
    assets = list(dict.fromkeys(asset for asset in assets if asset in MARKET_TICKERS))

    quality = source_quality(source_domain, corroborating_sources)
    impact = max(0, min(100, base_score + (8 if len(set(corroborating_sources or [])) >= 2 else 0)))
    confidence = max(10, min(98, int(quality * 0.62 + (20 if event_type != "GENERAL" else 0) + (8 if direction != "MIXED" else 0))))
    priority = "CRITICAL" if impact >= 85 else ("HIGH" if impact >= 70 else ("MEDIUM" if impact >= 45 else "LOW"))
    if event_type == "GENERAL":
        assets = []
    return {
        "event_type": event_type, "event_label_fa": label, "priority": priority,
        "impact_score": impact, "confidence_score": confidence, "direction": direction,
        "affected_assets": assets, "analysis_fa": rationale,
        "bull_case_fa": "در صورت تأیید روایت مثبت و همراهی حجم معاملات، دارایی‌های مرتبط می‌توانند حمایت شوند." if direction in ("POSITIVE", "RISK_ON") else "سناریوی مثبت نیازمند داده خلاف‌جهت و تأیید بازار است.",
        "bear_case_fa": "در صورت تشدید رویداد یا واکنش منفی بازار، فشار فروش و نوسان می‌تواند افزایش یابد." if direction in ("NEGATIVE", "RISK_OFF") else "سناریوی منفی در صورت تشدید ریسک یا شکست سطوح بازار فعال‌تر می‌شود.",
        "source_quality": quality, "market_confirmation": "NOT_CHECKED",
        "market_reaction_fa": "واکنش قیمت هنوز با داده زنده تطبیق داده نشده؛ هم‌زمانی قیمت و خبر نیز به‌تنهایی رابطه علّی را ثابت نمی‌کند.",
    }

def fetch_market_reaction(session, asset):
    ticker = MARKET_TICKERS.get(asset)
    if not ticker:
        return {"status": "UNAVAILABLE", "reason": "NO_TICKER_MAPPING"}
    try:
        response = session.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/" + quote(ticker, safe=""),
            params={"range": "1d", "interval": "5m"}, timeout=8,
            headers={"User-Agent": "Mozilla/5.0 IndependentRadar/1.0"},
        )
        response.raise_for_status()
        result = (response.json().get("chart", {}).get("result") or [])[0]
        timestamps = result.get("timestamp") or []
        closes = ((result.get("indicators", {}).get("quote") or [{}])[0].get("close") or [])
        points = [(int(ts), float(close)) for ts, close in zip(timestamps, closes) if close is not None]
        if len(points) < 2:
            return {"status": "UNAVAILABLE", "reason": "INSUFFICIENT_POINTS"}
        latest_ts, latest = points[-1]
        cutoff = latest_ts - 3600
        prior = next((price for ts, price in points if cutoff <= ts < latest_ts), points[-2][1])
        change = ((latest / prior) - 1) * 100 if prior else 0.0
        return {"status": "AVAILABLE", "ticker": ticker, "last_price": latest,
                "change_approx_1h_pct": round(change, 3), "timestamp": latest_ts}
    except Exception as exc:
        return {"status": "UNAVAILABLE", "reason": type(exc).__name__}
