"""Standalone public-market discovery engine. No Render, exchange or order code."""
from __future__ import annotations
import html, json, os, sqlite3
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote
import requests
from independent_radar.news_radar import NewsRadar

DEX = "https://api.dexscreener.com"
COINGECKO = "https://api.coingecko.com/api/v3"
MARKET_IDS = {"BTC":"bitcoin","ETH":"ethereum","SOL":"solana","XRP":"ripple","LINK":"chainlink"}
SUPPORTED_CHAINS = {"solana","ethereum","base","bsc","arbitrum","polygon","optimism","avalanche","sui","ton"}
ALERT_COOLDOWN_HOURS = 24
RESEARCH_ONLY = True
TRADE_AUTHORIZATION = "NO_TRADE"

def utc_now():
    return datetime.now(timezone.utc).isoformat()

def _number(value):
    try:
        n=float(value)
        return n if n == n and n not in (float("inf"),float("-inf")) else None
    except (TypeError,ValueError):
        return None

def _age_hours(created_ms, now=None):
    value=_number(created_ms)
    if value is None or value <= 0: return None
    now=now or datetime.now(timezone.utc)
    created=datetime.fromtimestamp(value/1000,tz=timezone.utc)
    return max(0.0,(now-created).total_seconds()/3600)

def score_pair(pair):
    """Explainable multi-window momentum screen; not a buy signal or contract audit."""
    liquidity=_number((pair.get("liquidity") or {}).get("usd")) or 0.0
    volumes=pair.get("volume") or {}
    changes=pair.get("priceChange") or {}
    txns=pair.get("txns") or {}
    volume24=_number(volumes.get("h24")) or 0.0
    volume1h=_number(volumes.get("h1")) or 0.0
    change24=_number(changes.get("h24"))
    change1h=_number(changes.get("h1"))
    h1=txns.get("h1") or {}
    buys=_number(h1.get("buys")) or 0.0
    sells=_number(h1.get("sells")) or 0.0
    total=buys+sells
    buy_ratio=buys/total if total else None
    hourly_baseline=volume24/24 if volume24 else 0.0
    volume_acceleration=volume1h/hourly_baseline if hourly_baseline else 0.0
    age=_age_hours(pair.get("pairCreatedAt"))
    score=min(25,int(liquidity/6000))+min(20,int(volume24/5000))
    if age is not None: score += 15 if 2 <= age <= 2160 else (5 if age < 2 else 3)
    if change24 is not None:
        score += 10 if 0 <= change24 <= 60 else (5 if -15 <= change24 < 0 else 1)
    if liquidity > 0:
        ratio=volume24/liquidity
        score += 5 if 0.15 <= ratio <= 5 else 1
    if volume_acceleration >= 2: score += 10
    if buy_ratio is not None and buy_ratio >= .58: score += 10
    score=max(0,min(100,score))
    dump=(change1h is not None and change1h <= -15) or (
        change24 is not None and change24 > 80 and change1h is not None and change1h < -5
    ) or (liquidity < 5000 and sells > buys*2 and total >= 10)
    strong=(liquidity >= 50000 and volume1h >= 15000 and volume_acceleration >= 2.5
        and buy_ratio is not None and buy_ratio >= .62 and change1h is not None
        and 2 <= change1h <= 20 and (change24 is None or change24 <= 80) and (age or 0) >= 1)
    early=(liquidity >= 20000 and volume24 >= 15000 and volume1h >= 5000
        and volume_acceleration >= 2 and buy_ratio is not None and buy_ratio >= .58
        and change1h is not None and 1 <= change1h <= 25
        and (change24 is None or -10 <= change24 <= 80) and (age or 0) >= .5)
    if dump: status="POSSIBLE_DUMP"
    elif strong: status="STRONG_SETUP"
    elif early: status="EARLY_SIGNAL"
    elif liquidity < 10000 or volume24 < 5000 or (change24 is not None and change24 > 150):
        status="HIGH_RISK"
    elif age is None or age < .5: status="NEW_UNVERIFIED"
    elif liquidity >= 50000 and volume24 >= 25000 and score >= 55 and (change24 is None or change24 <= 100):
        status="QUALIFIED_RESEARCH"
    else: status="WATCH"
    flags=[name for name,cond in (
        ("LOW_LIQUIDITY",liquidity<10000),("LOW_VOLUME",volume24<5000),
        ("EXTREME_24H_MOVE",change24 is not None and abs(change24)>100),
        ("NEGATIVE_1H_REVERSAL",change1h is not None and change1h<=-10),
        ("LOW_BUY_PRESSURE",buy_ratio is not None and buy_ratio<.45),
        ("VERY_NEW_OR_UNKNOWN_AGE",age is None or age<.5)) if cond]
    return {"score":score,"status":status,"risk_flags":flags,
        "age_hours":round(age,2) if age is not None else None,
        "volume_1h_usd":volume1h,"buy_ratio_1h":round(buy_ratio,3) if buy_ratio is not None else None,
        "volume_acceleration_1h":round(volume_acceleration,2)}


class RadarEngine:
    def __init__(self,db_path=None,session=None):
        data_dir=Path(os.getenv("INDEPENDENT_RADAR_DATA_DIR","./independent_radar_data"))
        data_dir.mkdir(parents=True,exist_ok=True)
        self.db_path=str(db_path or os.getenv("INDEPENDENT_RADAR_DB_PATH",str(data_dir/"independent_radar.db")))
        self.session=session or requests
        self.initialize()
        self.news = NewsRadar(self.db_path, session=self.session)

    @contextmanager
    def connect(self):
        db=sqlite3.connect(self.db_path,timeout=20)
        db.row_factory=sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def initialize(self):
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS discoveries(
                chain_id TEXT NOT NULL, token_address TEXT NOT NULL, token_name TEXT, token_symbol TEXT,
                pair_address TEXT, pair_url TEXT, price_usd REAL, liquidity_usd REAL, volume_24h_usd REAL,
                change_1h_pct REAL, change_24h_pct REAL, fdv_usd REAL, pair_created_at_ms INTEGER,
                age_hours REAL, score INTEGER NOT NULL, status TEXT NOT NULL, risk_flags_json TEXT NOT NULL,
                source TEXT NOT NULL, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
                alerted_at TEXT, raw_json TEXT NOT NULL, PRIMARY KEY(chain_id,token_address))""")
            db.execute("""CREATE TABLE IF NOT EXISTS watchlist(
                chain_id TEXT NOT NULL, token_address TEXT NOT NULL, added_at TEXT NOT NULL, note TEXT DEFAULT '',
                PRIMARY KEY(chain_id,token_address))""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_independent_discovery_status ON discoveries(status)")

    def _get_json(self,url,params=None):
        response=self.session.get(url,params=params,timeout=15,headers={"User-Agent":"IndependentRadar/1.0"})
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _candidate(pair,source,target_address=None):
        chain=str(pair.get("chainId") or "").lower()
        base=pair.get("baseToken") or {}
        quote_token=pair.get("quoteToken") or {}
        target=str(target_address or "").strip().lower()
        base_address=str(base.get("address") or "").strip()
        quote_address=str(quote_token.get("address") or "").strip()
        if target and base_address.lower()==target:
            token=base
            price_usd=_number(pair.get("priceUsd"))
        elif target and quote_address.lower()==target:
            token=quote_token
            base_price=_number(pair.get("priceUsd"))
            price_native=_number(pair.get("priceNative"))
            price_usd=base_price/price_native if base_price is not None and price_native and price_native>0 else None
        elif target:
            return None
        else:
            token=base
            price_usd=_number(pair.get("priceUsd"))
        address=str(token.get("address") or "").strip()
        if not chain or not address: return None
        metrics=score_pair(pair); changes=pair.get("priceChange") or {}
        return {"chain_id":chain,"token_address":address,"token_name":str(token.get("name") or "Unknown"),
            "token_symbol":str(token.get("symbol") or "?"),"pair_address":str(pair.get("pairAddress") or ""),
            "pair_url":str(pair.get("url") or ""),"price_usd":price_usd,
            "liquidity_usd":_number((pair.get("liquidity") or {}).get("usd")),
            "volume_24h_usd":_number((pair.get("volume") or {}).get("h24")),
            "change_1h_pct":_number(changes.get("h1")),"change_24h_pct":_number(changes.get("h24")),
            "fdv_usd":_number(pair.get("fdv")),"pair_created_at_ms":int(_number(pair.get("pairCreatedAt")) or 0) or None,
            "age_hours":metrics["age_hours"],"score":metrics["score"],"status":metrics["status"],
            "volume_1h_usd":metrics["volume_1h_usd"],"buy_ratio_1h":metrics["buy_ratio_1h"],
            "volume_acceleration_1h":metrics["volume_acceleration_1h"],
            "risk_flags_json":json.dumps(metrics["risk_flags"]),"source":source,
            "last_seen_at":utc_now(),"raw_json":json.dumps(pair,ensure_ascii=False,default=str)}

    def _upsert(self,row):
        now=utc_now()
        fields=("chain_id","token_address","token_name","token_symbol","pair_address","pair_url","price_usd",
            "liquidity_usd","volume_24h_usd","change_1h_pct","change_24h_pct","fdv_usd","pair_created_at_ms",
            "age_hours","score","status","risk_flags_json","source","raw_json")
        with self.connect() as db:
            db.execute(f"INSERT INTO discoveries({','.join(fields)},first_seen_at,last_seen_at) "
                f"VALUES({','.join('?' for _ in fields)},?,?) ON CONFLICT(chain_id,token_address) DO UPDATE SET "+
                ",".join(f"{key}=excluded.{key}" for key in fields[2:])+",last_seen_at=excluded.last_seen_at",
                [row.get(k) for k in fields]+[now,now])

    def _save_pairs(self,pairs,source,target_address=None):
        best={}
        for pair in pairs:
            row=self._candidate(pair,source,target_address=target_address)
            if not row: continue
            key=(row["chain_id"],row["token_address"])
            if key not in best or (row["liquidity_usd"] or 0)>(best[key]["liquidity_usd"] or 0): best[key]=row
        for row in best.values(): self._upsert(row)
        return sorted(best.values(),key=lambda x:(x["score"],x["liquidity_usd"] or 0),reverse=True)

    def search(self,query,limit=20):
        query=str(query or "").strip()
        if len(query)<2: raise ValueError("عبارت جست‌وجو باید حداقل دو نویسه داشته باشد.")
        payload=self._get_json(f"{DEX}/latest/dex/search",{"q":query})
        pairs=[p for p in (payload.get("pairs") or []) if str(p.get("chainId") or "").lower() in SUPPORTED_CHAINS]
        return self._save_pairs(pairs[:max(1,min(limit,40))],"MANUAL_SEARCH")

    def scan_latest(self,limit=40,send_alerts=True):
        profiles=[]; errors=[]
        for endpoint in ("token-profiles/latest/v1","token-boosts/latest/v1"):
            try:
                payload=self._get_json(f"{DEX}/{endpoint}")
                if isinstance(payload,list): profiles.extend(payload)
            except Exception as exc:
                errors.append(type(exc).__name__)
        deduped={}
        for profile in profiles:
            key=(str(profile.get("chainId") or "").lower(),str(profile.get("tokenAddress") or "").strip())
            if key[0] and key[1]: deduped[key]=profile
        profiles=list(deduped.values())
        # Filter supported chains BEFORE applying the limit: previously the
        # first 12 profiles were taken and unsupported chains discarded,
        # so a cycle could screen a single asset.
        supported=[pr for pr in profiles
                   if str(pr.get("chainId") or "").lower() in SUPPORTED_CHAINS
                   and str(pr.get("tokenAddress") or "").strip()]
        candidates=[]
        for profile in supported[:max(1,min(limit,60))]:
            chain=str(profile.get("chainId") or "").lower(); address=str(profile.get("tokenAddress") or "").strip()
            try:
                payload=self._get_json(f"{DEX}/latest/dex/tokens/{quote(address,safe='')}")
                pairs=[p for p in (payload.get("pairs") or []) if str(p.get("chainId") or "").lower()==chain]
                candidates.extend(self._save_pairs(pairs,"AUTO_DISCOVERY",target_address=address))
            except Exception as exc: errors.append(type(exc).__name__)
        unique={(r["chain_id"],r["token_address"]):r for r in candidates}
        rows=sorted(unique.values(),key=lambda x:x["score"],reverse=True)
        alerts=[]
        if send_alerts:
            for row in rows:
                if row["status"] in {"QUALIFIED_RESEARCH","EARLY_SIGNAL","STRONG_SETUP","POSSIBLE_DUMP"}:
                    try:
                        result=self._notify_if_due(row)
                    except Exception as exc:
                        result={"status":"FAILED","symbol":row.get("token_symbol","?"),"reason":type(exc).__name__}
                    if result: alerts.append(result)
        return {"screened_profiles":len(profiles),"supported_profiles":len(supported),"found":len(rows),"qualified":sum(r["status"]=="QUALIFIED_RESEARCH" for r in rows),
                "alerts":alerts,"errors":errors[:8],"items":rows}

    def fetch_validation_snapshot(self, chain_id, token_address):
        """Fetch a fresh DEX price snapshot for an already-issued research signal."""
        chain = str(chain_id or "").strip().lower()
        address = str(token_address or "").strip()
        if chain not in SUPPORTED_CHAINS or not address:
            return None
        payload = self._get_json(f"{DEX}/latest/dex/tokens/{quote(address, safe='')}")
        pairs = [
            pair for pair in (payload.get("pairs") or [])
            if str(pair.get("chainId") or "").lower() == chain
        ]
        rows = [
            self._candidate(pair, "SIGNAL_VALIDATION", target_address=address)
            for pair in pairs
        ]
        rows = [row for row in rows if row and _number(row.get("price_usd")) is not None and _number(row.get("price_usd")) > 0]
        if not rows:
            return None
        return max(rows, key=lambda row: _number(row.get("liquidity_usd")) or 0)

    @staticmethod
    def build_token_report(row):
        """Build one evidence-labelled Persian research report for dashboard and Telegram."""
        try:
            raw=json.loads(row.get("raw_json") or "{}")
        except (TypeError, ValueError):
            raw={}
        base=raw.get("baseToken") or {}
        quote_token=raw.get("quoteToken") or {}
        price=_number(row.get("price_usd"))
        liquidity=_number(row.get("liquidity_usd"))
        volume24=_number(row.get("volume_24h_usd"))
        fdv=_number(row.get("fdv_usd"))
        txns=(raw.get("txns") or {}).get("h1") or {}
        buys=_number(txns.get("buys"))
        sells=_number(txns.get("sells"))
        total=(buys or 0)+(sells or 0)
        buy_ratio=(buys/total*100) if total else None
        age=_number(row.get("age_hours"))
        change1=_number(row.get("change_1h_pct"))
        change24=_number(row.get("change_24h_pct"))
        symbol=str(row.get("token_symbol") or "?").strip() or "?"
        name_raw=str(row.get("token_name") or "").strip()
        name=("نام ثبت‌نشده" if name_raw.casefold() in {"coin + coin","coin","unknown","n/a","none","null",""} else name_raw)
        chain=str(row.get("chain_id") or "نامشخص").lower()
        address=str(row.get("token_address") or "")
        def format_token_price(value):
            if value is None:
                return "قیمت معتبر موجود نیست"
            if value <= 0:
                return "قیمت صفر/نامعتبر؛ منبع داده باید بررسی شود"
            if value >= 0.01:
                return f"${value:,.2f}"
            import math
            decimals=min(16,max(2,4-math.floor(math.log10(abs(value)))))
            rendered=f"${value:,.{decimals}f}"
            return rendered.rstrip("0").rstrip(".")
        usd=lambda n: ("داده موجود نیست" if n is None else f"${n:,.2f}")
        buy_amount=(f"حدود {100/price:,.0f} توکن" if price and price>0 else "قابل محاسبه نیست؛ قیمت معتبر موجود نیست")
        price_text=format_token_price(price)
        volume_text=usd(volume24)
        liquidity_text=usd(liquidity)
        if buys is None or sells is None or total==0:
            whale_text="داده معتبر معاملات نهنگ در دسترس نیست؛ DexScreener اندازه کیف پول معامله‌گر را مشخص نمی‌کند."
            flow_text="خرید/فروش یک‌ساعته: داده کافی موجود نیست · نسبت خرید به فروش: نامشخص"
        else:
            whale_text="داده نهنگ در دسترس نیست؛ تعداد معاملات خرید/فروش معادل شناسایی نهنگ نیست."
            flow_text=f"تعداد معاملات خرید/فروش یک‌ساعته: {int(buys)}/{int(sells)} · سهم خرید: {buy_ratio:.1f}%"
        if age is None:
            age_text="سن استخر از داده موجود قابل تعیین نیست."
        else:
            age_text=f"از ایجاد استخر تا بررسی: حدود {age:.2f} ساعت."
        phase="فاز موج نامشخص؛ داده کندلی، ساختار سقف/کف و Swing معتبر برای طبقه‌بندی در دسترس نیست."
        invalidation_text="سطح ابطال معتبر موجود نیست؛ Swing Low یا حمایت ساختاری قابل‌تأیید در داده فعلی وجود ندارد."
        score=int(row.get("score") or 0)
        status=str(row.get("status") or "UNKNOWN")
        category="دسته‌بندی روایی از نام/نماد/DEX به‌تنهایی قابل تأیید نیست."
        volume_liquidity_ratio=(volume24/liquidity if volume24 is not None and liquidity is not None and liquidity>0 else None)
        pool_depth_text=(usd(liquidity)+" (نقدینگی کل استخر؛ عمق قابل معامله از این داده به‌تنهایی معلوم نیست)")
        ratio_text=(f"{volume_liquidity_ratio:.2f}x" if volume_liquidity_ratio is not None else "قابل محاسبه نیست")
        strengths=[]
        if liquidity is not None and liquidity>=25000: strengths.append("نقدینگی گزارش‌شده حداقل ۲۵٬۰۰۰ دلار است.")
        if volume_liquidity_ratio is not None: strengths.append(f"نسبت حجم ۲۴ساعته به نقدینگی: {ratio_text}.")
        if liquidity is not None: strengths.append(f"عمق/نقدینگی کل استخر: {pool_depth_text}.")
        if volume24 is not None and volume24>=100000: strengths.append("حجم ۲۴ساعته گزارش‌شده بیش از ۱۰۰٬۰۰۰ دلار است.")
        if not strengths: strengths.append("مزیت کمی با آستانه‌های پایه فعلی تأیید نشد.")
        risks=[]
        if liquidity is None or liquidity<10000: risks.append("نقدینگی پایین یا ناموجود است؛ ریسک لغزش و خروج بالا است.")
        if volume24 is None or volume24<5000: risks.append("حجم ۲۴ساعته پایین یا ناموجود است.")
        if change1 is not None and change1<=-10: risks.append("بازگشت منفی یک‌ساعته مشاهده شده است.")
        risks.extend(["وضعیت Honeypot، امکان فروش و مالیات فروش با داده فعلی تأیید نشده است.",
                      "امنیت قرارداد ممیزی نشده؛ وضعیت UNKNOWN را سالم تلقی نکن.",
                      "جریان نهنگ‌ها و مالکیت کیف پول‌های بزرگ مستقلاً قابل راستی‌آزمایی نیست."])
        if fdv and price:
            growth=f"FDV گزارش‌شده {usd(fdv)} است؛ سناریوهای صرفاً حسابی ۲x و ۵x به‌ترتیب قیمت تقریبی ${price*2:.10g} و ${price*5:.10g} هستند؛ پیش‌بینی یا احتمال تحقق نیست."
        else:
            growth="FDV/ارزش بازار معتبر در Snapshot موجود نیست؛ سناریوی ۲x تا ۵x محاسبه نمی‌شود و عددی حدس زده نخواهد شد."
        snapshot=row.get("last_seen_at") or row.get("first_seen_at") or ""
        freshness="زمان Snapshot در رکورد موجود نیست."
        if snapshot:
            try:
                snapshot_dt=datetime.fromisoformat(str(snapshot).replace("Z","+00:00"))
                if snapshot_dt.tzinfo is None: snapshot_dt=snapshot_dt.replace(tzinfo=timezone.utc)
                age_minutes=max(0.0,(datetime.now(timezone.utc)-snapshot_dt.astimezone(timezone.utc)).total_seconds()/60)
                freshness=("تازه (کمتر از ۱۵ دقیقه)" if age_minutes<15 else
                    "با تأخیر (۱۵ تا ۶۰ دقیقه)" if age_minutes<60 else "قدیمی (بیش از ۶۰ دقیقه)")
            except (TypeError,ValueError):
                freshness="زمان Snapshot نامعتبر است."
        dex=str(row.get("pair_url") or raw.get("url") or "")
        if chain=="solana":
            swap="https://jup.ag/swap/SOL-"+address if address else "https://jup.ag/"
            wallet="در Phantom یا Trust Wallet شبکه Solana را انتخاب کن؛ قرارداد را دستی تطبیق بده. لینک Swap صرفاً مسیر عمومی است و نباید جای بررسی قرارداد را بگیرد."
        else:
            swap=dex or "لینک بازار در دسترس نیست"
            wallet=f"در کیف پول سازگار با شبکه {chain}، شبکه و آدرس قرارداد را دستی تطبیق بده؛ از لینک ناشناس استفاده نکن."
        return {
            "title":f"🐋 INDEPENDENT RADAR · گزارش پژوهشی توکن | {name} ({symbol})",
            "status":status,"score":score,"chain":chain,"address":address,
            "price":price_text,"buy_amount":buy_amount,"liquidity":liquidity_text,
            "volume24":volume_text,"flow":flow_text,"whale":whale_text,
            "phase":phase,"age":age_text,"invalidation":invalidation_text,
            "category":category,"strengths":strengths,"risks":risks,
            "snapshot_at":snapshot or "ناموجود","freshness":freshness,
            "volume_liquidity_ratio":ratio_text,"pool_depth":pool_depth_text,
            "growth":growth,"wallet":wallet,"swap":swap,"dex":dex,
            "change1":("—" if change1 is None else f"{change1:+.2f}%"),
            "change24":("—" if change24 is None else f"{change24:+.2f}%"),
            "status_fa":{"STRONG_SETUP":"شتاب قوی؛ نیازمند بررسی","EARLY_SIGNAL":"فرصت زودهنگام نیازمند بررسی",
                "QUALIFIED_RESEARCH":"واجد شرایط پژوهشی","POSSIBLE_DUMP":"هشدار احتمال تخلیه",
                "HIGH_RISK":"ریسک بالا","NEW_UNVERIFIED":"جدید و تأییدنشده","WATCH":"فقط پایش"}.get(status,status),
            "source":"DexScreener"
        }

    @classmethod
    def format_token_report_telegram(cls,row):
        r=cls.build_token_report(row)
        e=lambda x: html.escape(str(x if x is not None else "—"),quote=True)
        strengths="\n".join("• "+e(x) for x in r["strengths"])
        risks="\n".join("• "+e(x) for x in r["risks"])
        return (
            f"🐋 <b>CRYPTO SUPER RADAR · رادار شکار فرصت‌ها</b>\n"
            f"🟠 <b>{e(r['status_fa'])}</b>\n\n"
            f"🧾 <b>بخش ۱ | شناسنامه و اعداد کلیدی</b>\n"
            f"نام و نماد ارز: <b>{e(r['title'].split('|')[-1].strip())}</b>\n"
            f"بلاک‌چین / شبکه: {e(r['chain'])}\nقیمت فعلی: {e(r['price'])}\n"
            f"مقدار قابل خرید با ۱۰۰ دلار: {e(r['buy_amount'])} (تخمینی؛ بدون کارمزد و لغزش)\n"
            f"نقدینگی استخر: {e(r['liquidity'])} · حجم ۲۴ساعته: {e(r['volume24'])}\n"
            f"تغییر قیمت: یک‌ساعته {e(r['change1'])} · ۲۴ساعته {e(r['change24'])}\n"
            f"Snapshot: {e(r['snapshot_at'])} · تازگی داده: {e(r['freshness'])}\n"
            f"نسبت حجم ۲۴ساعته/نقدینگی: {e(r['volume_liquidity_ratio'])} · عمق استخر: {e(r['pool_depth'])}\n"
            f"آدرس قرارداد: <code>{e(r['address'])}</code>\n\n"
            f"🐋 <b>جریان نهنگ‌ها در یک ساعت اخیر</b>\n{e(r['whale'])}\n{e(r['flow'])}\n\n"
            f"🚀 <b>بخش پامپ/دامپ و خط قرمز ریسک</b>\n"
            f"دسته‌بندی: {e(r['category'])}\nفاز موج: {e(r['phase'])}\n{e(r['age'])}\n"
            f"سطح ابطال: {e(r['invalidation'])}\n"
            f"امتیاز غربال پژوهشی: {r['score']}/100 · وضعیت: {e(r['status_fa'])}\n\n"
            f"🧠 <b>روایت و احساسات بازار (داده مستقل موجود نیست)</b>\n"
            f"روایت اجتماعی مستقلاً راستی‌آزمایی نشده است؛ نسبت معاملات به‌تنهایی احساسات بازار یا فعالیت نهنگ‌ها را ثابت نمی‌کند.\n"
            f"نقاط قوت:\n{strengths}\nنقاط ضعف و هشدارها:\n{risks}\n"
            f"سناریوی رشد و افق پیگیری (پژوهشی): {e(r['growth'])}\n\n"
            f"🛡️ <b>بخش ۳ | راهنمای امن استفاده از کیف پول</b>\n"
            f"{e(r['wallet'])}\nبازکردن بازار/Swap: {e(r['swap'])}\n"
            f"نمودار و جفت‌ارز: {e(r['dex'])}\n"
            f"⚠️ آدرس قرارداد و شبکه را پیش از هر Swap دوباره بررسی کن؛ Seed Phrase یا کلید خصوصی را هرگز وارد نکن.\n\n"
            f"📡 <b>بخش ۴ | داشبورد زنده</b>\n"
            f"گزارش کامل در داشبورد Independent Radar: https://iman121-crypto-super-radar-dashboard.hf.space\n"
            f"وضعیت سیستم: پژوهشی · سیگنال پژوهشی، بدون توصیه خرید و بدون سفارش خودکار. NO_TRADE"
        )

    @classmethod
    def format_token_report_html(cls,row):
        r=cls.build_token_report(row)
        e=lambda x: html.escape(str(x if x is not None else "—"),quote=True)
        list_html=lambda values: "".join("<li>"+e(v)+"</li>" for v in values)
        return (f"<article class='token-report' dir='rtl' style='background-color:#ffffff !important;color:#0f172a !important;border:1px solid #cbd5e1 !important'><h3>{e(r['title'])}</h3>"
            f"<p><b>🟠 {e(r['status_fa'])}</b> · امتیاز پژوهشی {r['score']}/100</p>"
            f"<h4>🧾 بخش ۱ | شناسنامه و اعداد کلیدی</h4>"
            f"<p>شبکه: {e(r['chain'])} · قیمت: {e(r['price'])}<br>مقدار تقریبی با ۱۰۰ دلار: {e(r['buy_amount'])}<br>"
            f"نقدینگی: {e(r['liquidity'])} · حجم ۲۴ساعته: {e(r['volume24'])}<br>"
            f"تغییر یک‌ساعته: {e(r['change1'])} · ۲۴ساعته: {e(r['change24'])}<br>"
            f"Snapshot: {e(r['snapshot_at'])} · تازگی: {e(r['freshness'])}<br>"
            f"نسبت حجم/نقدینگی: {e(r['volume_liquidity_ratio'])} · عمق استخر: {e(r['pool_depth'])}<br>"
            f"قرارداد: <code dir='ltr'>{e(r['address'])}</code></p>"
            f"<h4>🐋 جریان نهنگ‌ها</h4><p>{e(r['whale'])}<br>{e(r['flow'])}</p>"
            f"<h4>🚀 پامپ/دامپ و ریسک</h4><p>{e(r['category'])}<br>{e(r['phase'])}<br>{e(r['age'])}<br>{e(r['invalidation'])}</p>"
            f"<h4>🧠 روایت و احساسات بازار (داده مستقل موجود نیست)</h4><ul>{list_html(r['strengths'])}{list_html(r['risks'])}</ul><p>{e(r['growth'])}</p>"
            f"<h4>🛡️ راهنمای کیف پول</h4><p>{e(r['wallet'])}<br><a href='{e(r['swap'])}' target='_blank' rel='noopener'>بازکردن بازار / Swap</a><br>"
            f"<a href='{e(r['dex'])}' target='_blank' rel='noopener'>نمودار DexScreener</a></p>"
            f"<h4>📡 بخش ۴ | داشبورد زنده</h4><p>پژوهشی · NO_TRADE · بدون سفارش‌گذاری</p></article>")

    def _notify_if_due(self,row):
        token=os.getenv("INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN","").strip()
        chat=os.getenv("INDEPENDENT_RADAR_TELEGRAM_CHAT_ID","").strip()
        if not token or not chat: return {"status":"NOT_CONFIGURED","symbol":row["token_symbol"]}
        now=datetime.now(timezone.utc)
        with self.connect() as db:
            rec=db.execute("SELECT alerted_at FROM discoveries WHERE chain_id=? AND token_address=?",
                (row["chain_id"],row["token_address"])).fetchone()
            last=rec["alerted_at"] if rec else None
            if last:
                try:
                    cooldown_hours=1 if row.get("status")=="POSSIBLE_DUMP" else ALERT_COOLDOWN_HOURS
                    if (now-datetime.fromisoformat(last)).total_seconds()<cooldown_hours*3600: return None
                except ValueError: pass
        message=self.format_token_report_telegram(row)
        if len(message.encode("utf-16-le"))//2 > 4096:
            plain=html.unescape(message)
            plain=__import__("re").sub(r"<[^>]*>", "", plain)
            suffix="\n… گزارش برای رعایت سقف تلگرام کوتاه شد."
            message=plain.encode("utf-16-le")[:7800].decode("utf-16-le","ignore")+suffix
        if len(message.encode("utf-16-le"))//2 > 4096:
            return {"status":"FAILED","symbol":row.get("token_symbol","?"),"reason":"MESSAGE_TOO_LONG"}
        try:
            response=self.session.post(f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id":chat,"text":message,
                      **({"parse_mode":"HTML"} if "<b>" in message or "<code>" in message else {}),
                      "disable_web_page_preview":True},timeout=15)
            response.raise_for_status(); payload=response.json()
            if not payload.get("ok"):
                return {"status":"FAILED","symbol":row.get("token_symbol","?"),"reason":"TELEGRAM_API_REJECTED"}
        except Exception as exc:
            return {"status":"FAILED","symbol":row.get("token_symbol","?"),"reason":type(exc).__name__}
        with self.connect() as db:
            db.execute("UPDATE discoveries SET alerted_at=? WHERE chain_id=? AND token_address=?",
                (utc_now(),row["chain_id"],row["token_address"]))
        return {"status":"SENT","symbol":row["token_symbol"],"message_id":(payload.get("result") or {}).get("message_id")}

    def add_watchlist(self,chain_id,token_address,note=""):
        chain=str(chain_id or "").strip().lower(); address=str(token_address or "").strip()
        if chain not in SUPPORTED_CHAINS or len(address)<8: raise ValueError("شبکه یا آدرس قرارداد معتبر نیست.")
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO watchlist(chain_id,token_address,added_at,note) VALUES(?,?,?,?)",
                (chain,address,utc_now(),str(note)[:240]))
        return True

    def get_watchlist(self):
        with self.connect() as db:
            rows=db.execute("""SELECT w.chain_id,w.token_address,w.added_at,w.note,d.token_name,d.token_symbol,
                d.price_usd,d.status FROM watchlist w LEFT JOIN discoveries d
                ON d.chain_id=w.chain_id AND d.token_address=w.token_address ORDER BY w.added_at DESC""").fetchall()
            return [dict(r) for r in rows]

    def get_discoveries(self,limit=80):
        with self.connect() as db:
            rows=db.execute("""SELECT * FROM discoveries ORDER BY CASE status
                WHEN 'STRONG_SETUP' THEN 0 WHEN 'EARLY_SIGNAL' THEN 1 WHEN 'POSSIBLE_DUMP' THEN 2 WHEN 'QUALIFIED_RESEARCH' THEN 3 WHEN 'WATCH' THEN 4 WHEN 'NEW_UNVERIFIED' THEN 5 ELSE 6 END,
                score DESC,last_seen_at DESC LIMIT ?""",(max(1,min(limit,200)),)).fetchall()
            return [dict(r) for r in rows]

    def market_snapshot(self):
        ids=",".join(MARKET_IDS.values())
        return self._get_json(f"{COINGECKO}/simple/price",{"ids":ids,"vs_currencies":"usd","include_24hr_change":"true"})

    def telegram_test(self):
        """Send one explicit, non-trading test message and return a secret-safe result."""
        token=os.getenv("INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN","").strip()
        chat=os.getenv("INDEPENDENT_RADAR_TELEGRAM_CHAT_ID","").strip()
        if not token or not chat:
            return {"status":"NOT_CONFIGURED"}
        message=("🧪 <b>تست اتصال Independent Radar</b>\n"
                 "این یک پیام آزمایشی است؛ موتور فقط پژوهشی است و هیچ سفارشی ارسال نمی‌کند. NO_TRADE.")
        try:
            response=self.session.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id":chat,"text":message,"parse_mode":"HTML","disable_web_page_preview":True},
                timeout=15,
            )
            response.raise_for_status()
            payload=response.json()
            if not payload.get("ok"):
                return {"status":"FAILED","reason":"TELEGRAM_API_REJECTED"}
            return {"status":"SENT","message_id":(payload.get("result") or {}).get("message_id")}
        except Exception as exc:
            # Never return exception text: HTTP clients may include the bot token in the URL.
            return {"status":"FAILED","reason":type(exc).__name__}
    def telegram_status(self):
        return "پیکربندی شده" if os.getenv("INDEPENDENT_RADAR_TELEGRAM_BOT_TOKEN","").strip() and os.getenv("INDEPENDENT_RADAR_TELEGRAM_CHAT_ID","").strip() else "تنظیم نشده؛ Secretهای مستقل را در Space وارد کن"
