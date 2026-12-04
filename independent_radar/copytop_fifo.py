"""Copy.top discovery sync and verified-fill FIFO for PAPER_MIRROR.

Copy.top BUY/SELL tape is not an execution receipt. USD-only events remain pending;
only fills with a transaction hash, quantity and execution price enter FIFO/FIRE.
"""
import json
import os
import sqlite3
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from contextlib import contextmanager
from crypto_super_radar.database import connect_database
from pathlib import Path
import requests


def _d(value, field, allow_zero=False):
    try:
        n = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{field} must be a finite number")
    if not n.is_finite() or (n < 0 if allow_zero else n <= 0):
        raise ValueError(f"{field} must be {'non-negative' if allow_zero else 'positive'} and finite")
    return n


class CopyTopFIFO:
    def __init__(self, db_path, session=None, base_url="https://copy.top/v1"):
        self.path = str(db_path)
        if not (os.getenv("TURSO_DATABASE_URL") and os.getenv("TURSO_AUTH_TOKEN")): Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.session = session or requests.Session()
        self.base_url = base_url.rstrip("/")
        self.init_db()

    @contextmanager
    def db(self):
        c = connect_database(self.path)
        if hasattr(c, "row_factory"): c.row_factory = sqlite3.Row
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
            c.execute("""CREATE TABLE IF NOT EXISTS copytop_events(
                event_key TEXT PRIMARY KEY, handle TEXT NOT NULL, name TEXT,
                event_at TEXT NOT NULL, side TEXT NOT NULL, chain TEXT NOT NULL,
                token TEXT NOT NULL, symbol TEXT, usd REAL, payload_json TEXT NOT NULL,
                fill_status TEXT NOT NULL DEFAULT 'AWAITING_VERIFIED_FILL',
                collected_at TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS copytop_meta(
                key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS copytop_leaderboard(
                handle TEXT PRIMARY KEY, name TEXT, rank INTEGER, realized_pnl REAL,
                roi REAL, win_rate REAL, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS fifo_fills(
                id INTEGER PRIMARY KEY, wallet TEXT NOT NULL, fill_id TEXT NOT NULL,
                tx_hash TEXT NOT NULL, log_index TEXT NOT NULL, chain TEXT NOT NULL,
                token TEXT NOT NULL, side TEXT NOT NULL, quantity TEXT NOT NULL,
                execution_price TEXT NOT NULL, fee_usd TEXT NOT NULL,
                executed_at TEXT NOT NULL, UNIQUE(wallet,fill_id))""")
            c.execute("""CREATE TABLE IF NOT EXISTS fifo_matches(
                id INTEGER PRIMARY KEY, wallet TEXT NOT NULL, token TEXT NOT NULL,
                buy_fill_id TEXT NOT NULL, sell_fill_id TEXT NOT NULL,
                quantity TEXT NOT NULL, buy_cost_usd TEXT NOT NULL,
                sell_proceeds_usd TEXT NOT NULL, realized_pnl_usd TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS fifo_realized_closes(
                id INTEGER PRIMARY KEY, wallet TEXT NOT NULL, close_id TEXT NOT NULL,
                chain TEXT NOT NULL, token TEXT NOT NULL, closed_at TEXT NOT NULL,
                quantity TEXT NOT NULL, cost_basis_usd TEXT NOT NULL,
                proceeds_usd TEXT NOT NULL, realized_pnl_usd TEXT NOT NULL,
                realized_return_pct TEXT NOT NULL, outcome TEXT NOT NULL,
                UNIQUE(wallet,close_id))""")

    def _get(self, path, params):
        r = self.session.get(f"{self.base_url}/{path}", params=params, timeout=15)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            raise ValueError("unexpected Copy.top response")
        return data

    @staticmethod
    def _list(data, *keys):
        return next((data[k] for k in keys if isinstance(data.get(k), list)), [])

    def sync(self):
        """Poll leaderboard and tape; never promote a USD-only event into a fill."""
        lb = self._get("traders", {"window":"7d","sort":"realized","platform":"fomo","limit":6})
        leaders = self._list(lb, "traders", "leaderboard", "results")
        now = datetime.now(timezone.utc).isoformat()
        handles = []
        with self.db() as c:
            for i, row in enumerate(leaders, 1):
                handle = str(row.get("handle") or row.get("wallet") or "").strip()
                if not handle:
                    continue
                handles.append(handle)
                c.execute("""INSERT INTO copytop_leaderboard
                    (handle,name,rank,realized_pnl,roi,win_rate,updated_at,payload_json)
                    VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(handle) DO UPDATE SET
                    name=excluded.name,rank=excluded.rank,realized_pnl=excluded.realized_pnl,
                    roi=excluded.roi,win_rate=excluded.win_rate,updated_at=excluded.updated_at,
                    payload_json=excluded.payload_json""",
                    (handle,row.get("name"),int(row.get("rank") or i),
                     row.get("realized") or row.get("realizedPnl") or row.get("pnl"),
                     row.get("roi"),row.get("winRate") or row.get("win_rate"),
                     now,json.dumps(row,sort_keys=True)))
            cur = c.execute("SELECT value FROM copytop_meta WHERE key='cursor'").fetchone()
            params = {"limit":30}
            if cur:
                params["since"] = cur["value"]
            if handles:
                params["traders"] = ",".join(handles[:25])
        tape = self._get("trades", params)
        events = self._list(tape, "trades", "events", "results")
        added = 0
        with self.db() as c:
            for row in events:
                handle, side = str(row.get("handle") or "").strip(), str(row.get("side") or "").lower()
                chain, token, at = str(row.get("chain") or "").lower(), str(row.get("token") or "").strip(), str(row.get("at") or "")
                if not (handle and side in ("buy","sell") and chain and token and at):
                    continue
                key = str(row.get("id") or "|".join((handle,at,side,chain,token,str(row.get("usd") or ""))))
                added += c.execute("""INSERT OR IGNORE INTO copytop_events
                    (event_key,handle,name,event_at,side,chain,token,symbol,usd,payload_json,collected_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (key,handle,row.get("name"),at,side,chain,token,row.get("symbol"),
                     row.get("usd"),json.dumps(row,sort_keys=True),now)).rowcount
            if tape.get("cursor"):
                c.execute("""INSERT INTO copytop_meta(key,value) VALUES('cursor',?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value""",(str(tape["cursor"]),))
        return {"leaders_seen":len(handles),"events_seen":len(events),
                "events_added":added,"events_pending_fill":self.pending_count()}

    def pending_count(self):
        with self.db() as c:
            return int(c.execute("SELECT COUNT(*) FROM copytop_events WHERE fill_status='AWAITING_VERIFIED_FILL'").fetchone()[0])

    def pending_events(self, limit=50):
        with self.db() as c:
            rows=c.execute("""SELECT event_key,handle,event_at,side,chain,token,symbol,usd,fill_status
                FROM copytop_events WHERE fill_status='AWAITING_VERIFIED_FILL'
                ORDER BY event_at DESC LIMIT ?""",(int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def record_verified_fill(self, wallet, tx_hash, log_index, chain, token, side,
                             quantity, execution_price, executed_at, fee_usd=0):
        """Import operator-verified receipt data; this function does not query chain RPC itself."""
        wallet, tx_hash = str(wallet or "").strip(), str(tx_hash or "").strip()
        log_index, chain, token = str(log_index if log_index is not None else "").strip(), str(chain or "").lower().strip(), str(token or "").strip()
        side, executed_at = str(side or "").lower().strip(), str(executed_at or "").strip()
        if not all((wallet,tx_hash,log_index,chain,token,executed_at)):
            raise ValueError("wallet, tx_hash, log_index, chain, token and executed_at are required")
        try:
            parsed_at = datetime.fromisoformat(executed_at.replace("Z", "+00:00"))
            if parsed_at.tzinfo is None:
                raise ValueError("executed_at must include a timezone")
            executed_at = parsed_at.astimezone(timezone.utc).isoformat()
        except ValueError as exc:
            raise ValueError("executed_at must be timezone-aware ISO-8601") from exc
        if side not in ("buy","sell"):
            raise ValueError("side must be buy or sell")
        qty, price, fee = _d(quantity,"quantity"), _d(execution_price,"execution_price"), _d(fee_usd,"fee_usd",True)
        fill_id = f"{tx_hash}:{log_index}"
        with self.db() as c:
            trader = c.execute("SELECT status,loss_streak FROM traders WHERE wallet=?",(wallet,)).fetchone()
            if not trader:
                raise ValueError("register trader and PAPER_MIRROR capital before importing fills")
            if c.execute("SELECT 1 FROM fifo_fills WHERE wallet=? AND fill_id=?",(wallet,fill_id)).fetchone():
                return {"status":"DUPLICATE_IGNORED","fire_status":trader["status"]}
            c.execute("""INSERT INTO fifo_fills(wallet,fill_id,tx_hash,log_index,chain,token,side,
                quantity,execution_price,fee_usd,executed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (wallet,fill_id,tx_hash,log_index,chain,token,side,str(qty),str(price),str(fee),executed_at))
            if side == "buy":
                return {"status":"BUY_RECORDED","fill_id":fill_id,"fire_status":trader["status"]}
            buys=c.execute("""SELECT * FROM fifo_fills WHERE wallet=? AND chain=? AND token=?
                AND side='buy' AND executed_at<=? ORDER BY executed_at,id""",
                (wallet,chain,token,executed_at)).fetchall()
            remaining, cost, proceeds = qty, Decimal("0"), Decimal("0")
            matches=[]
            for b in buys:
                prior=c.execute("SELECT quantity FROM fifo_matches WHERE wallet=? AND buy_fill_id=?",
                                (wallet,b["fill_id"])).fetchall()
                already=sum((Decimal(x["quantity"]) for x in prior),Decimal("0"))
                available=Decimal(b["quantity"])-already
                if available <= 0:
                    continue
                take=min(available,remaining)
                buy_cost=take*Decimal(b["execution_price"])+Decimal(b["fee_usd"])*take/Decimal(b["quantity"])
                sell_proceeds=take*price-fee*take/qty
                matches.append((b["fill_id"],take,buy_cost,sell_proceeds,sell_proceeds-buy_cost))
                cost += buy_cost
                proceeds += sell_proceeds
                remaining -= take
                if remaining == 0:
                    break
            if remaining > 0:
                raise ValueError("INSUFFICIENT_VERIFIED_BUY_QUANTITY: FIFO sell rejected and rolled back")
            for bid, q, bc, sp, pnl_part in matches:
                c.execute("""INSERT INTO fifo_matches(wallet,token,buy_fill_id,sell_fill_id,quantity,
                    buy_cost_usd,sell_proceeds_usd,realized_pnl_usd) VALUES(?,?,?,?,?,?,?,?)""",
                    (wallet,token,bid,fill_id,str(q),str(bc),str(sp),str(pnl_part)))
            pnl=proceeds-cost
            ret=pnl/cost*Decimal("100")
            outcome="WIN" if pnl>0 else ("LOSS" if pnl<0 else "BREAKEVEN")
            c.execute("""INSERT INTO fifo_realized_closes(wallet,close_id,chain,token,closed_at,quantity,
                cost_basis_usd,proceeds_usd,realized_pnl_usd,realized_return_pct,outcome)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (wallet,fill_id,chain,token,executed_at,str(qty),str(cost),str(proceeds),str(pnl),str(ret),outcome))
            # Feed verified realized closes into the existing weekly ranker / FIRE dashboard.
            c.execute("""INSERT INTO closes(wallet,trade_id,closed_at,outcome,return_pct,
                source_notional,entry,stop) VALUES(?,?,?,?,?,?,?,0)""",
                (wallet,fill_id,executed_at,outcome,float(ret),float(cost),float(cost/qty)))
            status=trader["status"]
            streak=int(trader["loss_streak"])
            if status == "ACTIVE":
                streak = streak+1 if outcome=="LOSS" else 0
                status = "FIRED" if streak>=2 else "ACTIVE"
                c.execute("UPDATE traders SET loss_streak=?,status=?,updated_at=? WHERE wallet=?",
                          (streak,status,executed_at,wallet))
            return {"status":"REALIZED_CLOSE","fill_id":fill_id,"realized_pnl_usd":str(pnl),
                    "realized_return_pct":str(ret),"outcome":outcome,"loss_streak":streak,
                    "fire_status":status}
