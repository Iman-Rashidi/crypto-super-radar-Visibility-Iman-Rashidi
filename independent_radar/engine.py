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
    def _candidate(pair,source):
        chain=str(pair.get("chainId") or "").lower()
        base=pair.get("baseToken") or {}
        address=str(base.get("address") or "").strip()
        if not chain or not address: return None
        metrics=score_pair(pair); changes=pair.get("priceChange") or {}
        return {"chain_id":chain,"token_address":address,"token_name":str(base.get("name") or "Unknown"),
            "token_symbol":str(base.get("symbol") or "?"),"pair_address":str(pair.get("pairAddress") or ""),
            "pair_url":str(pair.get("url") or ""),"price_usd":_number(pair.get("priceUsd")),
            "liquidity_usd":_number((pair.get("liquidity") or {}).get("usd")),
            "volume_24h_usd":_number((pair.get("volume") or {}).get("h24")),
            "change_1h_pct":_number(changes.get("h1")),"change_24h_pct":_number(changes.get("h24")),
            "fdv_usd":_number(pair.get("fdv")),"pair_created_at_ms":int(_number(pair.get("pairCreatedAt")) or 0) or None,
            "age_hours":metrics["age_hours"],"score":metrics["score"],"status":metrics["status"],
            "volume_1h_usd":metrics["volume_1h_usd"],"buy_ratio_1h":metrics["buy_ratio_1h"],
            "volume_acceleration_1h":metrics["volume_acceleration_1h"],
            "risk_flags_json":json.dumps(metrics["risk_flags"]),"source":source,
            "raw_json":json.dumps(pair,ensure_ascii=False,default=str)}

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

    def _save_pairs(self,pairs,source):
        best={}
        for pair in pairs:
            row=self._candidate(pair,source)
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

    def scan_latest(self,limit=12,send_alerts=True):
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
        candidates=[]
        for profile in profiles[:max(1,min(limit,20))]:
            chain=str(profile.get("chainId") or "").lower(); address=str(profile.get("tokenAddress") or "").strip()
            if chain not in SUPPORTED_CHAINS or not address: continue
            try:
                payload=self._get_json(f"{DEX}/latest/dex/tokens/{quote(address,safe='')}")
                pairs=[p for p in (payload.get("pairs") or []) if str(p.get("chainId") or "").lower()==chain]
                candidates.extend(self._save_pairs(pairs,"AUTO_DISCOVERY"))
            except Exception as exc: errors.append(type(exc).__name__)
        unique={(r["chain_id"],r["token_address"]):r for r in candidates}
        rows=sorted(unique.values(),key=lambda x:x["score"],reverse=True)
        alerts=[]
        if send_alerts:
            for row in rows:
                if row["status"] in {"QUALIFIED_RESEARCH","EARLY_SIGNAL","STRONG_SETUP","POSSIBLE_DUMP"}:
                    result=self._notify_if_due(row)
                    if result: alerts.append(result)
        return {"found":len(rows),"qualified":sum(r["status"]=="QUALIFIED_RESEARCH" for r in rows),
                "alerts":alerts,"errors":errors[:8],"items":rows}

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
        safe=lambda value: html.escape(str(value if value is not None else "—"),quote=True)
        message=("📡 <b>INDEPENDENT RADAR · کشف پژوهشی جدید</b>\n"
            f"نام: <b>{safe(row['token_name'])}</b> ({safe(row['token_symbol'])})\nشبکه: <code>{safe(row['chain_id'])}</code>\n"
            f"امتیاز: <b>{row['score']}/100</b> · وضعیت: <b>{safe(row['status'])}</b>\n"
            f"نقدینگی USD: {row['liquidity_usd'] or 0:,.0f} · حجم ۲۴ساعته USD: {row['volume_24h_usd'] or 0:,.0f}\n"
            f"تغییر ۲۴ساعت: {row['change_24h_pct'] if row['change_24h_pct'] is not None else 'ناموجود'}%\n"
            f"قرارداد: <code>{safe(row['token_address'])}</code>\nنمودار: {safe(row['pair_url'])}\n"
            "امتیاز صرفاً فیلتر پژوهشی است؛ ممیزی قرارداد یا توصیه خرید نیست. NO_TRADE.")
        response=self.session.post(f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id":chat,"text":message,"parse_mode":"HTML","disable_web_page_preview":True},timeout=15)
        response.raise_for_status(); payload=response.json()
        if not payload.get("ok"): raise RuntimeError("Telegram API did not confirm delivery")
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
