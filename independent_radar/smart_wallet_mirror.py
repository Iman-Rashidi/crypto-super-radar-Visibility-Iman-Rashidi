"""Isolated PAPER_MIRROR ledger. No wallet connection or order execution."""
import os, sqlite3, math, html
from pathlib import Path
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from crypto_super_radar.database import connect_database, storage_backend

def copy_size(source_notional, trader_capital, mirror_capital, multiplier, max_risk_pct, entry, stop):
    vals=[float(v) for v in (source_notional,trader_capital,mirror_capital,multiplier,max_risk_pct,entry,stop)]
    if not all(math.isfinite(v) for v in vals): raise ValueError("all inputs must be finite")
    source,capital,mirror,mult,risk,entry,stop=vals
    if min(source,capital,mirror,entry,stop)<=0 or mult<0 or not 0<risk<=100: raise ValueError("invalid sizing inputs")
    distance=abs(entry-stop)/entry
    if not 0<distance<1: raise ValueError("valid stop-loss distance required")
    raw=source/capital*mirror*mult; cap=mirror*risk/100/distance; notional=min(raw,cap)
    return {"raw_notional":raw,"copy_notional":notional,"copy_quantity":notional/entry,
            "risk_amount":notional*distance,"risk_budget":mirror*risk/100,"risk_capped":notional<raw}

class SmartWalletMirror:
    def __init__(self,db_path=None,require_turso=False):
        root=Path(os.getenv("INDEPENDENT_RADAR_DATA_DIR","./independent_radar_data")); root.mkdir(parents=True,exist_ok=True)
        self.path=str(db_path or os.getenv("INDEPENDENT_RADAR_MIRROR_DB_PATH",root/"smart_wallet_mirror.sqlite3"))
        self.storage_backend=storage_backend()
        if require_turso and self.storage_backend != "TURSO_CLOUD_SQLITE":
            raise RuntimeError("DURABLE_TURSO_STORAGE_REQUIRED_FOR_INDEPENDENT_RADAR")
        Path(self.path).parent.mkdir(parents=True,exist_ok=True); self.init_db()
    @contextmanager
    def db(self):
        c=connect_database(self.path)
        if hasattr(c,"row_factory"): c.row_factory=sqlite3.Row
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()
    def init_db(self):
        with self.db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS traders(wallet TEXT PRIMARY KEY,label TEXT NOT NULL,capital REAL NOT NULL,status TEXT NOT NULL DEFAULT 'ACTIVE',loss_streak INTEGER NOT NULL DEFAULT 0,updated_at TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS closes(id INTEGER PRIMARY KEY,wallet TEXT NOT NULL,trade_id TEXT NOT NULL,closed_at TEXT NOT NULL,outcome TEXT NOT NULL,return_pct REAL NOT NULL,source_notional REAL NOT NULL,entry REAL NOT NULL,stop REAL NOT NULL,UNIQUE(wallet,trade_id))")
            c.execute("CREATE TABLE IF NOT EXISTS copied_closes(id INTEGER PRIMARY KEY,close_id INTEGER UNIQUE NOT NULL,wallet TEXT NOT NULL,closed_at TEXT NOT NULL,notional REAL NOT NULL,quantity REAL NOT NULL,pnl REAL NOT NULL,outcome TEXT NOT NULL,risk_amount REAL NOT NULL)")
    def register(self,wallet,label,capital):
        if not wallet or float(capital)<=0: raise ValueError("wallet and positive capital required")
        with self.db() as c:
            c.execute("INSERT INTO traders(wallet,label,capital,updated_at) VALUES(?,?,?,?) ON CONFLICT(wallet) DO UPDATE SET label=excluded.label,capital=excluded.capital,updated_at=excluded.updated_at",(wallet,label or wallet,float(capital),datetime.now(timezone.utc).isoformat()))
    def trader(self,wallet):
        with self.db() as c: r=c.execute("SELECT * FROM traders WHERE wallet=?",(wallet,)).fetchone()
        return dict(r) if r else None
    def record_close(self,wallet,trade_id,outcome,return_pct,source_notional,entry,stop,mirror_capital,multiplier,max_risk_pct,closed_at=None):
        outcome=str(outcome).upper(); ret=float(return_pct)
        if outcome not in ("WIN","LOSS","BREAKEVEN"): raise ValueError("invalid outcome")
        if (outcome=="WIN" and ret<=0) or (outcome=="LOSS" and ret>=0) or (outcome=="BREAKEVEN" and ret!=0): raise ValueError("outcome and signed return disagree")
        stamp=closed_at or datetime.now(timezone.utc).isoformat()
        with self.db() as c:
            t=c.execute("SELECT * FROM traders WHERE wallet=?",(wallet,)).fetchone()
            if not t: raise ValueError("unregistered trader")
            if c.execute("SELECT 1 FROM closes WHERE wallet=? AND trade_id=?",(wallet,trade_id)).fetchone(): return {"status":"DUPLICATE_IGNORED","copied":False,"wallet_status":t["status"]}
            cur=c.execute("INSERT INTO closes(wallet,trade_id,closed_at,outcome,return_pct,source_notional,entry,stop) VALUES(?,?,?,?,?,?,?,?)",(wallet,trade_id,stamp,outcome,ret,float(source_notional),float(entry),float(stop)))
            sizing=None; copied=False
            if t["status"]=="ACTIVE":
                sizing=copy_size(source_notional,t["capital"],mirror_capital,multiplier,max_risk_pct,entry,stop)
                c.execute("INSERT INTO copied_closes(close_id,wallet,closed_at,notional,quantity,pnl,outcome,risk_amount) VALUES(?,?,?,?,?,?,?,?)",(cur.lastrowid,wallet,stamp,sizing["copy_notional"],sizing["copy_quantity"],sizing["copy_notional"]*ret/100,outcome,sizing["risk_amount"]))
                copied=True
            streak=t["loss_streak"]+1 if outcome=="LOSS" else 0; status=t["status"]
            if status=="ACTIVE" and streak>=2: status="FIRED"
            c.execute("UPDATE traders SET status=?,loss_streak=?,updated_at=? WHERE wallet=?",(status,streak,stamp,wallet))
            return {"status":"RECORDED","wallet_status":status,"loss_streak":streak,"copied":copied,"sizing":sizing}
    def weekly_rank(self,now=None):
        now=now or datetime.now(timezone.utc); cutoff=(now-timedelta(days=7)).isoformat(); ranked=[]
        with self.db() as c:
            traders=c.execute("SELECT * FROM traders WHERE status='ACTIVE'").fetchall()
            for t in traders:
                rows=c.execute("SELECT outcome,return_pct FROM closes WHERE wallet=? AND closed_at>=? ORDER BY closed_at DESC",(t["wallet"],cutoff)).fetchall()
                if not rows: continue
                last=c.execute("SELECT outcome,return_pct FROM closes WHERE wallet=? ORDER BY closed_at DESC,id DESC LIMIT 6",(t["wallet"],)).fetchall()
                growth=math.prod(1+float(r["return_pct"])/100 for r in rows)-1; win=sum(r["outcome"]=="WIN" for r in last)/len(last)*100
                avg=sum(float(r["return_pct"]) for r in last)/len(last); vol=math.sqrt(sum((float(r["return_pct"])-avg)**2 for r in last)/len(last))
                score=.5*max(0,min(100,50+growth*5000))+.3*win+.2*max(0,min(100,100-vol*10))
                ranked.append({"wallet":t["wallet"],"label":t["label"],"weekly_return_pct":growth*100,"last6":[r["outcome"] for r in last],"win_rate_pct":win,"score":score})
        ranked.sort(key=lambda x:(-x["score"],-x["weekly_return_pct"],x["wallet"]))
        return [dict(rank=i+1,**r) for i,r in enumerate(ranked[:6])]
    def copied_history(self,limit=100):
        with self.db() as c: return [dict(r) for r in c.execute("SELECT * FROM copied_closes ORDER BY closed_at DESC,id DESC LIMIT ?",(limit,))]
    def dashboard_html(self):
        ranks=self.weekly_rank(); history=self.copied_history()
        rr="".join("<tr><td>{}</td><td>{}</td><td>{:+.2f}%</td><td>{:.1f}%</td><td>{}</td></tr>".format(r["rank"],html.escape(r["label"]),r["weekly_return_pct"],r["win_rate_pct"]," / ".join(r["last6"])) for r in ranks) or "<tr><td colspan='5'>No verified weekly closes yet</td></tr>"
        cr="".join("<tr><td>{}</td><td>{}</td><td>{:,.2f}</td><td>{:+,.2f}</td></tr>".format(html.escape(r["wallet"]),html.escape(r["outcome"]),r["notional"],r["pnl"]) for r in history) or "<tr><td colspan='4'>No copied closes yet</td></tr>"
        with self.db() as c:
            fired=c.execute("SELECT wallet,label,status,loss_streak FROM traders WHERE status IN ('FIRED','SUSPENDED') ORDER BY updated_at DESC").fetchall()
        fr="".join("<tr><td>{}</td><td>{}</td><td>{}</td></tr>".format(html.escape(r["label"]),html.escape(r["wallet"]),html.escape(r["status"]+" · "+str(r["loss_streak"]))) for r in fired) or "<tr><td colspan='3'>No suspended traders</td></tr>"
        return ("<h3>Smart Wallet Mirror · PAPER_MIRROR</h3><h4>Weekly Top Ranker #1–#6</h4><table>"+rr+"</table>"
                "<h4>EVERY COPIED CLOSE</h4><table>"+cr+"</table><h4>FIRE AT 2 L · FIRED / SUSPENDED</h4><table>"+fr+"</table>")
