"""Whale pump-tracking protocol: evidence only, paper outcomes, NO_TRADE.

Discovery: large holders + early pool buyers. A transfer is never a buy;
only a swap with quote outflow + token inflow counts as an early buy.
Wash/self trades and same-cluster round trips are excluded from alerts.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional
import html

@dataclass(frozen=True)
class Swap:
    wallet: str; token: str; chain: str; ts: int; quote_usd: float
    token_delta: float; liquidity_usd: Optional[float]=None
    tx: str=""; cluster: Optional[str]=None; is_pool: bool=False
    @property
    def is_buy(self): return self.quote_usd>0 and self.token_delta>0
    @property
    def is_sell(self): return self.quote_usd<0 and self.token_delta<0

def discover_wallets(holders: Iterable[Mapping[str,Any]], min_usd=5000.0):
    out=[]
    for h in holders:
        usd=float(h.get("balance_usd") or 0)
        if usd>=min_usd and h.get("address") and not h.get("is_contract"):
            out.append({"wallet":str(h["address"]),"balance_usd":usd,
                        "supply_pct":h.get("supply_pct"),"source":"top_holder_sample",
                        "coverage":"PARTIAL"})
    return sorted(out,key=lambda x:-x["balance_usd"])

def filter_wash(swaps: Iterable[Swap], window_s=3600):
    """Drop self/pool and same wallet/cluster buy+sell round trips in window."""
    rows=[s for s in swaps if not s.is_pool]
    bad=set()
    for i,a in enumerate(rows):
        for j,b in enumerate(rows):
            if i>=j or a.token!=b.token: continue
            same=a.wallet==b.wallet or (a.cluster and a.cluster==b.cluster)
            if same and abs(a.ts-b.ts)<=window_s and ((a.is_buy and b.is_sell) or (a.is_sell and b.is_buy)):
                bad.update((i,j))
    return [s for i,s in enumerate(rows) if i not in bad], len(bad)

def evaluate(swaps, *, liquidity_usd=None, liquidity_locked=None,
             safety_ok=None, min_buy_usd=1000.0, min_wallets=3):
    clean,washed=filter_wash(swaps)
    buys=[s for s in clean if s.is_buy and s.quote_usd>=min_buy_usd]
    wallets={s.wallet for s in buys}; clusters={s.cluster or s.wallet for s in buys}
    total=sum(s.quote_usd for s in buys)
    liq=liquidity_usd if liquidity_usd is not None else next((s.liquidity_usd for s in buys if s.liquidity_usd),None)
    reasons=[]
    if len(clusters)<min_wallets: reasons.append(f"کیف مستقل کمتر از {min_wallets}")
    if liq is None or liq<10000: reasons.append("نقدینگی کم/نامعلوم")
    if liquidity_locked is not True: reasons.append("قفل نقدینگی ثابت نشده")
    if safety_ok is not True: reasons.append("امنیت قرارداد ثابت نشده")
    score=min(100, len(clusters)*15 + min(30,int(total/1000)*5) + (20 if liq and liq>=50000 else 10 if liq and liq>=10000 else 0))
    alert=not reasons and score>=65
    return {"alert":alert,"score":score,"early_buy_usd":total,
            "independent_wallets":len(clusters),"wallets":sorted(wallets),
            "wash_excluded":washed,"liquidity_usd":liq,"reasons_fa":reasons,
            "trade_authorization":"NO_TRADE","mode":"PAPER_ONLY"}

def telegram_alert(token, chain, contract, result, price_usd=None):
    if not result["alert"]: return None
    e=lambda v: html.escape(str(v))
    return ("🐋 <b>هشدار نهنگ قبل از پامپ</b>\n"
      f"توکن: <b>{e(token)}</b> · {e(chain)} · امتیاز {result['score']}/100\n"
      f"خرید زودهنگام تأییدشده: ${result['early_buy_usd']:,.0f} · کیف مستقل: {result['independent_wallets']}\n"
      f"نقدینگی: ${result['liquidity_usd']:,.0f} · قیمت: {e(price_usd)}\n"
      f"قرارداد: <code>{e(contract)}</code>\n"
      "کیف‌ها:\n"+"\n".join(f"<code>{e(w)}</code>" for w in result["wallets"][:5])+
      "\n⚠️ پژوهشی/کاغذی، سیگنال خرید قطعی نیست · NO_TRADE")

def paper_outcome(entry_price, prices: Mapping[str,Optional[float]]):
    if not entry_price or entry_price<=0: return {"status":"UNKNOWN"}
    out={"status":"PAPER","entry":entry_price}
    for k,p in prices.items():
        out[k]=None if not p else round((p/entry_price-1)*100,2)
    vals=[v for v in out.values() if isinstance(v,(int,float))]
    out["hit_2x"]=any(v>=100 for v in vals); out["hit_5x"]=any(v>=400 for v in vals)
    return out

def learn_weights(records):
    """records: [{signals:{name:bool}, hit_2x:bool}] -> bounded weights."""
    stats={}
    for r in records:
        for name,on in (r.get("signals") or {}).items():
            if on:
                s=stats.setdefault(name,[0,0]); s[0]+=1; s[1]+=bool(r.get("hit_2x"))
    return {k:{"n":n,"hit_rate":round(h/n,3) if n else None,
               "weight":round(max(.5,min(1.5,.5+(h/n if n else 0))),3)}
            for k,(n,h) in stats.items()}
