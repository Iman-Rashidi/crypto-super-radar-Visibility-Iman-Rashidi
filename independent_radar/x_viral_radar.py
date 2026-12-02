"""Public-source VIP X and viral-token radar for Independent Radar."""
from __future__ import annotations
import hashlib, html, os, re, xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
import requests

VIP_ACCOUNTS={"elonmusk":"Elon Musk","vitalikbuterin":"Vitalik Buterin","cz_binance":"CZ (Changpeng Zhao)","cz":"CZ (Changpeng Zhao)","realdonaldtrump":"Donald Trump","saylor":"Michael Saylor","brian_armstrong":"Brian Armstrong","aantonop":"Andreas Antonopoulos","balajis":"Balaji Srinivasan","naval":"Naval Ravikant"}
CRYPTO_TERMS=re.compile(r"\b(bitcoin|btc|ethereum|eth|crypto|cryptocurrency|blockchain|solana|sol|xrp|ripple|defi|memecoin|meme coin|stablecoin|token|web3|binance|etf)\b",re.I)
CASHTAG_RE=re.compile(r"(?<![A-Za-z0-9])\$([A-Za-z][A-Za-z0-9]{1,14})\b")
SYMBOL_RE=re.compile(r"\b(BTC|ETH|SOL|XRP|BNB|DOGE|ADA|AVAX|LINK|SUI|PEPE|WIF|BONK)\b",re.I)
DEX_BASE="https://api.dexscreener.com"
DEFAULT_NITTER_HOSTS=("https://nitter.poast.org","https://nitter.privacydev.net")
MIN_LIQUIDITY_USD=float(os.getenv("X_VIRAL_MIN_LIQUIDITY_USD","25000"))
MIN_VOLUME_24H_USD=float(os.getenv("X_VIRAL_MIN_VOLUME_24H_USD","10000"))
REQUEST_TIMEOUT=(2,4)

def detect_vip(author="",url="",feed_title=""):
    candidates=[]
    if author:candidates.append(author.strip().lstrip("@").lower())
    if url:candidates.extend(p.lstrip("@") for p in urlparse(url).path.lower().split("/") if p)
    if feed_title:candidates.append(feed_title.strip().lstrip("@").lower())
    for candidate in candidates:
        candidate=candidate.split()[0].strip(":@,") if candidate else ""
        if candidate in VIP_ACCOUNTS:return VIP_ACCOUNTS[candidate]
    return None

def extract_cashtags(text):
    found={m.upper() for m in CASHTAG_RE.findall(text or "")}
    found.update(m.upper() for m in SYMBOL_RE.findall(text or ""))
    return sorted(found)

def _parse_time(value):
    if not value:return None
    try:dt=parsedate_to_datetime(value)
    except (TypeError,ValueError,OverflowError):
        try:dt=datetime.fromisoformat(value.replace("Z","+00:00"))
        except (TypeError,ValueError):return None
    if dt.tzinfo is None:dt=dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)

def score_vip_post(*,is_vip,crypto_relevant,age_minutes,has_cashtag,dex_liquidity_usd=0.0):
    score=(30 if is_vip else 0)+(25 if crypto_relevant else 0)+(10 if has_cashtag else 0)
    if age_minutes is not None:score+=20 if age_minutes<=30 else 12 if age_minutes<=180 else 5 if age_minutes<=720 else 0
    score+=15 if dex_liquidity_usd>=MIN_LIQUIDITY_USD else 0
    if dex_liquidity_usd<MIN_LIQUIDITY_USD:score=min(score,64)
    return max(0,min(100,int(score)))

def liquidity_status(liquidity_usd,volume_24h_usd):
    if liquidity_usd<MIN_LIQUIDITY_USD or volume_24h_usd<MIN_VOLUME_24H_USD:return "LIQUIDITY_TRAP_RISK"
    return "DEX_LIQUIDITY_CORROBORATED"

def select_unambiguous_token_match(tokens):
    """Return a contract only when the symbol maps to exactly one chain/address pair."""
    unique = {(str(t.get("chain") or "").lower(), str(t.get("contract") or "").lower()): t for t in (tokens or []) if t.get("chain") and t.get("contract")}
    return next(iter(unique.values())) if len(unique) == 1 else None

class XViralRadar:
    def __init__(self,session=None,max_items=80):
        self.session=session or requests.Session()
        self.session.headers.update({"User-Agent":"IndependentRadar/1.0 public RSS DexScreener"})
        self.max_items=max_items
        self._items,self._seen,self._alerted,self._source_status=[],set(),set(),{}

    def _feed_urls(self):
        configured=[x.strip() for x in os.getenv("INDEPENDENT_RADAR_X_RSS_URLS","").split(";") if x.strip()]
        if configured:return [("configured_rss",u) for u in configured]
        hosts=[x.strip().rstrip("/") for x in os.getenv("INDEPENDENT_RADAR_NITTER_HOSTS",";".join(DEFAULT_NITTER_HOSTS)).split(";") if x.strip()]
        feeds=[(handle,f"{host}/{handle}/rss") for host in hosts for handle in VIP_ACCOUNTS]
        feeds.append(("public_x_index","https://news.google.com/rss/search?q=site%3Ax.com%20(bitcoin%20OR%20crypto%20OR%20ethereum%20OR%20solana)&hl=en-US&gl=US&ceid=US:en"))
        return feeds

    def _json(self,url):
        r=self.session.get(url,timeout=REQUEST_TIMEOUT);r.raise_for_status();return r.json()

    def _rss(self,label,url):
        r=self.session.get(url,timeout=REQUEST_TIMEOUT);r.raise_for_status()
        root=ET.fromstring(r.content);rows=[]
        for node in root.findall(".//item"):
            title=node.findtext("title") or "";link=node.findtext("link") or ""
            desc=node.findtext("description") or "";author=node.findtext("{http://purl.org/dc/elements/1.1/}creator") or node.findtext("author") or ""
            pub=node.findtext("pubDate") or ""
            try:dt=parsedate_to_datetime(pub)
            except Exception:dt=None
            if dt and dt.tzinfo is None:dt=dt.replace(tzinfo=timezone.utc)
            if dt:dt=dt.astimezone(timezone.utc)
            body=html.unescape(re.sub(r"\s+"," ",re.sub(r"<[^>]+>"," ",title+" "+desc))).strip()
            vip=detect_vip(author,link,label)
            if not vip and label=="configured_rss":vip=detect_vip(author,link,"")
            if link and body:rows.append({"kind":"VIP_X_POST" if vip else "PUBLIC_X_INDEX","source":"NITTER_RSS" if "nitter" in url else "PUBLIC_RSS","author":vip or author or "Public RSS","text":body[:1600],"url":link,"published_at":dt.isoformat() if dt else None,"published_dt":dt})
        return rows

    def _dex(self):
        out=[];seen=set()
        for kind,url in (("boost",DEX_BASE+"/token-boosts/latest/v1"),("profile",DEX_BASE+"/token-profiles/latest/v1")):
            try:
                payload=self._json(url)
                for row in (payload[:8] if isinstance(payload,list) else []):
                    chain=str(row.get("chainId") or "").lower();address=str(row.get("tokenAddress") or "")
                    key=(chain,address.lower())
                    if not chain or not address or key in seen:continue
                    seen.add(key)
                    try:pairs=self._json(f"{DEX_BASE}/token-pairs/v1/{chain}/{address}")
                    except Exception:pairs=[]
                    pair=max(pairs if isinstance(pairs,list) else [],key=lambda p:float((p.get("liquidity") or {}).get("usd") or 0),default={})
                    liq=float((pair.get("liquidity") or {}).get("usd") or 0);vol=float((pair.get("volume") or {}).get("h24") or 0)
                    base=pair.get("baseToken") or {};socials=(pair.get("info") or {}).get("socials") or []
                    xurl=next((s.get("url") for s in socials if str(s.get("type","")).lower() in {"x","twitter"}),"")
                    out.append({"kind":"VIRAL_TOKEN","source":"DEXSCREENER_"+kind.upper(),"name":base.get("name") or row.get("description") or "Unknown token","symbol":base.get("symbol") or row.get("symbol") or "","chain":chain,"contract":address,"liquidity_usd":liq,"volume_24h_usd":vol,"pair_url":pair.get("url") or row.get("url") or "","url":pair.get("url") or row.get("url") or "","x_url":xurl,"boost":float(row.get("totalAmount") or row.get("amount") or 0),"liquidity_status":liquidity_status(liq,vol)})
            except Exception as exc:self._source_status[kind]="SOURCE_DEGRADED:"+type(exc).__name__
        return out

    @staticmethod
    def _id(item):
        return hashlib.sha256(str(item.get("url") or item.get("text") or "").encode()).hexdigest()[:24]

    def scan(self):
        rows=[];fresh=[];now=datetime.now(timezone.utc)
        for label,url in self._feed_urls():
            try:rows.extend(self._rss(label,url));self._source_status[url]="OK"
            except Exception as exc:self._source_status[url]="SOURCE_DEGRADED:"+type(exc).__name__
        tokens=self._dex();lookup={}
        for t in tokens:lookup.setdefault(str(t.get("symbol") or "").upper(),[]).append(t)
        for row in rows:
            dt=row.pop("published_dt",None);age=max(0,(now-dt).total_seconds()/60) if dt else None
            symbols=extract_cashtags(row["text"]);matches=[t for sym in symbols for t in lookup.get(sym,[])]
            best=select_unambiguous_token_match(matches)
            score=score_vip_post(is_vip=row["kind"]=="VIP_X_POST",crypto_relevant=bool(CRYPTO_TERMS.search(row["text"])),age_minutes=age,has_cashtag=bool(symbols),dex_liquidity_usd=float(best.get("liquidity_usd") or 0) if best else 0)
            row.update({"id":self._id(row),"symbols":symbols,"related_tokens":sorted(matches,key=lambda t:t.get("liquidity_usd",0),reverse=True)[:3],"token_match_status":"UNAMBIGUOUS" if best else ("AMBIGUOUS_SYMBOL" if matches else "UNMATCHED"),"score":score,"priority":"CRITICAL" if score>=85 else "HIGH" if score>=70 else "WATCH","analysis_fa":f"منبع منتسب به {row['author']} درباره موضوع رمزارزی منتشر شده است. نمادها: {', '.join(symbols) or 'نامشخص'}. "+("تطبیق یکتای قرارداد در DexScreener انجام شد." if best else ("نماد به چند قرارداد/شبکه می‌خورد؛ تطبیق مبهم است و هشدار HIGH مسدود شد." if matches else "قرارداد و نقدینگی تأیید نشده؛ سیگنال خرید نیست."))})
            if row["id"] not in self._seen:self._seen.add(row["id"]);fresh.append(row)
        for t in tokens:
            liq,vol=float(t["liquidity_usd"]),float(t["volume_24h_usd"])
            score=min(100,(25 if liq>=MIN_LIQUIDITY_USD else 0)+(20 if vol>=MIN_VOLUME_24H_USD else 0)+(20 if t["boost"]>0 else 0)+(10 if t["x_url"] else 0)+(10 if t["pair_url"] else 0)+(15 if liq>=MIN_LIQUIDITY_USD*4 and vol>=MIN_VOLUME_24H_USD*3 else 0))
            if t["liquidity_status"]=="LIQUIDITY_TRAP_RISK":score=min(score,49)
            t.update({"id":self._id(t),"score":score,"priority":"CRITICAL" if score>=85 else "HIGH" if score>=70 else "WATCH","analysis_fa":"موج توکن در DexScreener؛ نقدینگی "+"$"+f"{liq:,.0f}"+" و حجم ۲۴ساعته "+"$"+f"{vol:,.0f}"+". "+("حداقل‌های نقدینگی/حجم پاس شده؛ این تأیید امنیت قرارداد یا توصیه خرید نیست." if t["liquidity_status"]=="DEX_LIQUIDITY_CORROBORATED" else "نقدینگی/حجم پایین؛ احتمال تله نقدینگی، فقط WATCH.")})
            if t["id"] not in self._seen:self._seen.add(t["id"]);fresh.append(t)
        fresh.sort(key=lambda x:x.get("score",0),reverse=True);self._items=(fresh+self._items)[:self.max_items]
        return fresh

    def get_recent_items(self,limit=30):return list(self._items[:limit])
    def source_status(self):return dict(self._source_status)

    def send_telegram_alerts(self,items,token,chat_id):
        if not token or not chat_id:return {"status":"NOT_CONFIGURED","sent":0}
        candidates=[x for x in items if x.get("priority") in {"HIGH","CRITICAL"} and x.get("id") not in self._alerted];sent=0
        for item in candidates[:8]:
            title=item.get("author") if item.get("kind")=="VIP_X_POST" else f"{item.get('name')} ($"+str(item.get("symbol"))+")"
            message=f"🐦 VIP & VIRAL X RADAR · {item['priority']} · {item['score']}/100\n{title}\n{item['analysis_fa']}\nمنبع: {item.get('url') or item.get('pair_url')}"
            try:
                r=self.session.post(f"https://api.telegram.org/bot{token}/sendMessage",json={"chat_id":chat_id,"text":message,"disable_web_page_preview":True},timeout=REQUEST_TIMEOUT);r.raise_for_status()
                if r.json().get("ok"):self._alerted.add(item["id"]);sent+=1
            except Exception:pass
        return {"status":"SENT" if sent else "NO_ALERT_SENT","sent":sent}
