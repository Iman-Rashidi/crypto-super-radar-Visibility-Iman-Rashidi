"""Automatic, exchange-free PAPER_MIRROR simulation for Independent Radar.

Copy.top tape events are treated as observed leader intent, not verified fills.
Entries/exits are simulated at DexScreener market quotes sampled by the polling
cycle. No wallet keys, exchange clients, transaction submission or real orders.
"""
from __future__ import annotations

import html
import json
import os
import sqlite3
from contextlib import contextmanager
from crypto_super_radar.database import connect_database
from datetime import datetime, timezone
from pathlib import Path

import requests

DEX_URL = "https://api.dexscreener.com/latest/dex/tokens/"
STARTING_CAPITAL = 1000.0
COPY_MULTIPLIER = 0.25
MAX_POSITION_USD = 50.0
MAX_RISK_PCT = 1.0
STOP_LOSS_PCT = -15.0
TAKE_PROFIT_PCT = 45.0
FIRE_AFTER_LOSSES = 2
POLL_SECONDS = 300


def _now():
    return datetime.now(timezone.utc).isoformat()


def _positive(value):
    try:
        n = float(value)
        return n if n > 0 and n < float("inf") else None
    except (TypeError, ValueError):
        return None


class PaperMirrorEngine:
    def __init__(self, db_path=None, copytop=None, session=None):
        root = Path(os.getenv("INDEPENDENT_RADAR_DATA_DIR", "./independent_radar_data"))
        root.mkdir(parents=True, exist_ok=True)
        self.path = str(db_path or os.getenv("INDEPENDENT_RADAR_MIRROR_DB_PATH", root / "smart_wallet_mirror.sqlite3"))
        if not (os.getenv("TURSO_DATABASE_URL") and os.getenv("TURSO_AUTH_TOKEN")): Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.copytop = copytop
        self.session = session or requests.Session()
        self.init_db()

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.path, timeout=20)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self):
        with self.db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS paper_traders(
                wallet TEXT PRIMARY KEY, label TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ACTIVE',
                loss_streak INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS paper_positions(
                position_id TEXT PRIMARY KEY, source_event_id TEXT NOT NULL UNIQUE,
                wallet TEXT NOT NULL, label TEXT NOT NULL, chain TEXT NOT NULL, token TEXT NOT NULL,
                symbol TEXT, entry_price REAL NOT NULL, current_price REAL NOT NULL,
                notional_usd REAL NOT NULL, quantity REAL NOT NULL, status TEXT NOT NULL,
                opened_at TEXT NOT NULL, closed_at TEXT, exit_price REAL, exit_reason TEXT,
                return_pct REAL, pnl_usd REAL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS paper_events(
                event_key TEXT PRIMARY KEY, action TEXT NOT NULL, processed_at TEXT NOT NULL,
                result TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS paper_mirror_notion_outbox(
                event_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL, delivered_at TEXT, last_error TEXT)""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_paper_positions_status ON paper_positions(status,wallet,chain,token)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_paper_notion_pending ON paper_mirror_notion_outbox(delivered_at,created_at)")

    @staticmethod
    def _account_equity(c):
        realized = float(c.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM paper_positions WHERE status='CLOSED'").fetchone()[0])
        unrealized = float(c.execute("""SELECT COALESCE(SUM(notional_usd * (current_price / entry_price - 1)),0)
            FROM paper_positions WHERE status='OPEN'""").fetchone()[0])
        return round(STARTING_CAPITAL + realized + unrealized, 8)

    @staticmethod
    def _enqueue_notion_event(c, event_id, event_type, payload):
        body = dict(payload)
        body["event_id"] = event_id
        body["event_type"] = event_type
        c.execute("""INSERT OR IGNORE INTO paper_mirror_notion_outbox
            (event_id,event_type,payload_json,created_at) VALUES(?,?,?,?)""",
            (event_id, event_type, json.dumps(body, ensure_ascii=False, sort_keys=True), _now()))

    def pending_notion_events(self, limit=25):
        with self.db() as c:
            rows = c.execute("""SELECT event_id,payload_json FROM paper_mirror_notion_outbox
                WHERE delivered_at IS NULL ORDER BY created_at,event_id LIMIT ?""", (int(limit),)).fetchall()
            return [{"event_id": r["event_id"], "payload": json.loads(r["payload_json"])} for r in rows]

    def pending_notion_events_count(self):
        with self.db() as c:
            return int(c.execute("SELECT COUNT(*) FROM paper_mirror_notion_outbox WHERE delivered_at IS NULL").fetchone()[0])

    def mark_notion_event_delivered(self, event_id):
        with self.db() as c:
            c.execute("UPDATE paper_mirror_notion_outbox SET delivered_at=?,last_error=NULL WHERE event_id=?",
                      (_now(), event_id))

    def mark_notion_event_error(self, event_id, error_type):
        with self.db() as c:
            c.execute("UPDATE paper_mirror_notion_outbox SET last_error=? WHERE event_id=?",
                      (str(error_type)[:80], event_id))

    def _price(self, chain, token):
        response = self.session.get(DEX_URL + str(token), timeout=12,
                                   headers={"User-Agent": "IndependentRadar-PaperMirror/1.0"})
        response.raise_for_status()
        data = response.json()
        pairs = data.get("pairs") if isinstance(data, dict) else None
        candidates = [p for p in (pairs or []) if str(p.get("chainId", "")).lower() == str(chain).lower()]
        candidates.sort(key=lambda p: float(((p.get("liquidity") or {}).get("usd")) or 0), reverse=True)
        for pair in candidates:
            base = str((pair.get("baseToken") or {}).get("address") or "").lower()
            quote = str((pair.get("quoteToken") or {}).get("address") or "").lower()
            price = _positive(pair.get("priceUsd"))
            if base == str(token).lower() and price:
                return price
            if quote == str(token).lower() and price:
                native = _positive(pair.get("priceNative"))
                if native:
                    return price / native
        return None

    def _ensure_trader(self, wallet, label):
        with self.db() as c:
            c.execute("""INSERT INTO paper_traders(wallet,label,updated_at) VALUES(?,?,?)
                ON CONFLICT(wallet) DO UPDATE SET label=excluded.label,updated_at=excluded.updated_at""",
                (wallet, label or wallet, _now()))
            return dict(c.execute("SELECT * FROM paper_traders WHERE wallet=?", (wallet,)).fetchone())

    def _open(self, event):
        wallet = str(event.get("handle") or "").strip()
        chain = str(event.get("chain") or "").lower().strip()
        token = str(event.get("token") or "").strip()
        event_key = str(event.get("event_key") or "")
        source_usd = _positive(event.get("usd"))
        if not all((wallet, chain, token, event_key)) or not source_usd:
            return "SKIPPED_MISSING_SOURCE_SIZE_OR_ID"
        trader = self._ensure_trader(wallet, event.get("name") or wallet)
        if trader["status"] != "ACTIVE":
            return "SKIPPED_FIRED_TRADER"
        price = self._price(chain, token)
        if not price:
            return "SKIPPED_NO_MARKET_PRICE"
        # 1% of equity is a hard risk ceiling; 15% stop implies <= $66.67,
        # so the stricter $50 per-position allocation remains binding.
        risk_cap = STARTING_CAPITAL * MAX_RISK_PCT / 100 / (abs(STOP_LOSS_PCT) / 100)
        notional = min(source_usd * COPY_MULTIPLIER, MAX_POSITION_USD, risk_cap)
        if notional <= 0:
            return "SKIPPED_ZERO_ALLOCATION"
        with self.db() as c:
            if c.execute("SELECT 1 FROM paper_events WHERE event_key=?", (event_key,)).fetchone():
                return "DUPLICATE_IGNORED"
            open_exposure = c.execute("SELECT COALESCE(SUM(notional_usd),0) FROM paper_positions WHERE status='OPEN'").fetchone()[0]
            if open_exposure + notional > STARTING_CAPITAL:
                return "SKIPPED_CAPITAL_LIMIT"
            stamp = _now()
            c.execute("""INSERT INTO paper_positions(position_id,source_event_id,wallet,label,chain,token,symbol,
                entry_price,current_price,notional_usd,quantity,status,opened_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,'OPEN',?)""",
                (event_key, event_key, wallet, event.get("name") or wallet, chain, token,
                 event.get("symbol"), price, price, notional, notional / price, stamp))
            c.execute("INSERT INTO paper_events VALUES(?,?,?,?)", (event_key, "BUY", stamp, "OPENED"))
            payload = {
                "occurred_at": stamp, "trader_name": event.get("name") or wallet,
                "trader_wallet": wallet, "symbol": event.get("symbol") or token,
                "chain": chain, "token": token, "entry_price": price, "exit_price": None,
                "return_pct": None, "exit_reason": "OPENED",
                "total_equity_usd": self._account_equity(c),
                "position_id": event_key, "notional_usd": notional,
            }
            self._enqueue_notion_event(c, f"paper:{event_key}:OPEN", "OPEN", payload)
        return "OPENED"

    def _close(self, position, price, reason):
        entry = float(position["entry_price"])
        ret = round((float(price) / entry - 1.0) * 100.0, 10)
        pnl = float(position["notional_usd"]) * ret / 100.0
        outcome = "LOSS" if pnl < 0 else ("WIN" if pnl > 0 else "BREAKEVEN")
        stamp = _now()
        with self.db() as c:
            changed = c.execute("""UPDATE paper_positions SET current_price=?,status='CLOSED',closed_at=?,
                exit_price=?,exit_reason=?,return_pct=?,pnl_usd=? WHERE position_id=? AND status='OPEN'""",
                (price, stamp, price, reason, ret, pnl, position["position_id"])).rowcount
            if not changed:
                return "ALREADY_CLOSED"
            trader = c.execute("SELECT loss_streak,status,label FROM paper_traders WHERE wallet=?", (position["wallet"],)).fetchone()
            streak = int(trader["loss_streak"]) + 1 if outcome == "LOSS" else 0
            was_active = trader["status"] == "ACTIVE"
            status = "FIRED" if was_active and streak >= FIRE_AFTER_LOSSES else trader["status"]
            c.execute("UPDATE paper_traders SET loss_streak=?,status=?,updated_at=? WHERE wallet=?",
                      (streak, status, stamp, position["wallet"]))
            common = {
                "occurred_at": stamp, "trader_name": position.get("label") or trader["label"],
                "trader_wallet": position["wallet"], "symbol": position.get("symbol") or position["token"],
                "chain": position["chain"], "token": position["token"],
                "entry_price": entry, "exit_price": float(price), "return_pct": ret,
                "exit_reason": reason, "pnl_usd": pnl, "outcome": outcome,
                "total_equity_usd": self._account_equity(c),
                "position_id": position["position_id"], "notional_usd": float(position["notional_usd"]),
            }
            self._enqueue_notion_event(c, f"paper:{position['position_id']}:CLOSED", "CLOSED", common)
            if was_active and status == "FIRED":
                fired = dict(common)
                fired["loss_streak"] = streak
                self._enqueue_notion_event(c, f"paper:{position['wallet']}:FIRE:{stamp}", "FIRE_AT_2_LOSSES", fired)
        return {"status": "CLOSED", "reason": reason, "return_pct": ret, "pnl_usd": pnl,
                "outcome": outcome, "loss_streak": streak, "trader_status": status}

    def _process_events(self):
        with self.db() as c:
            events = [dict(r) for r in c.execute("""SELECT e.* FROM copytop_events e
                LEFT JOIN paper_events p ON p.event_key=e.event_key
                WHERE p.event_key IS NULL ORDER BY e.event_at,e.event_key LIMIT 100""")]
        processed = 0
        for event in events:
            key = event["event_key"]
            if event["side"] == "buy":
                result = self._open(event)
                if (result.startswith("SKIPPED") and result != "SKIPPED_NO_MARKET_PRICE") or result == "DUPLICATE_IGNORED":
                    with self.db() as c:
                        c.execute("INSERT OR IGNORE INTO paper_events VALUES(?,?,?,?)",
                                  (key, "BUY", _now(), result))
                processed += 1
            elif event["side"] == "sell":
                with self.db() as c:
                    positions = [dict(r) for r in c.execute("""SELECT * FROM paper_positions
                        WHERE wallet=? AND chain=? AND token=? AND status='OPEN'""",
                        (event["handle"], event["chain"], event["token"]))]
                retry_sell = False
                for position in positions:
                    try:
                        price = self._price(position["chain"], position["token"])
                    except Exception:
                        price = None
                    if price:
                        self._close(position, price, "TRADER_SELL")
                    else:
                        retry_sell = True
                if not retry_sell:
                    with self.db() as c:
                        c.execute("INSERT OR IGNORE INTO paper_events VALUES(?,?,?,?)",
                                  (key, "SELL", _now(), "SELL_SIGNAL_PROCESSED"))
                processed += 1
        return processed

    def _monitor_positions(self):
        with self.db() as c:
            positions = [dict(r) for r in c.execute("SELECT * FROM paper_positions WHERE status='OPEN'")]
        checked = closed = 0
        for position in positions:
            try:
                price = self._price(position["chain"], position["token"])
            except Exception:
                continue
            if not price:
                continue
            checked += 1
            ret = round((price / float(position["entry_price"]) - 1.0) * 100.0, 10)
            if ret >= TAKE_PROFIT_PCT:
                self._close(position, price, "TAKE_PROFIT")
                closed += 1
            elif ret <= STOP_LOSS_PCT:
                self._close(position, price, "STOP_LOSS")
                closed += 1
            else:
                with self.db() as c:
                    c.execute("UPDATE paper_positions SET current_price=? WHERE position_id=? AND status='OPEN'",
                              (price, position["position_id"]))
        return {"checked": checked, "closed": closed}

    def cycle(self):
        if self.copytop is None:
            raise RuntimeError("Copy.top client is required for autonomous PAPER_MIRROR")
        sync = self.copytop.sync()
        processed = self._process_events()
        monitor = self._monitor_positions()
        return {"copytop": sync, "events_processed": processed, "price_monitor": monitor}

    def summary(self):
        with self.db() as c:
            open_rows = [dict(r) for r in c.execute("SELECT * FROM paper_positions WHERE status='OPEN' ORDER BY opened_at DESC")]
            closed_rows = [dict(r) for r in c.execute("SELECT * FROM paper_positions WHERE status='CLOSED' ORDER BY closed_at DESC LIMIT 100")]
            realized = float(c.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM paper_positions WHERE status='CLOSED'").fetchone()[0])
            traders = [dict(r) for r in c.execute("SELECT * FROM paper_traders ORDER BY updated_at DESC")]
        open_pnl = sum(float(r["notional_usd"]) * (float(r["current_price"]) / float(r["entry_price"]) - 1) for r in open_rows)
        return {"capital": STARTING_CAPITAL, "realized_pnl": realized, "unrealized_pnl": open_pnl,
                "open": open_rows, "closed": closed_rows, "traders": traders}

    def dashboard_html(self):
        s = self.summary()
        def money(x): return f"{float(x):+,.4f} USDT"
        def esc(x): return html.escape(str(x if x is not None else "—"), quote=True)
        opens = "".join(
            f"<tr><td>{esc(r['label'])}</td><td>{esc(r['symbol'] or r['token'])}</td>"
            f"<td>{float(r['entry_price']):.8g} → {float(r['current_price']):.8g}</td>"
            f"<td>{float(r['notional_usd']):.2f}</td><td>{(float(r['current_price'])/float(r['entry_price'])-1)*100:+.2f}%</td></tr>"
            for r in s["open"]) or "<tr><td colspan='5'>پوزیشن باز ثبت نشده است.</td></tr>"
        closes = "".join(
            f"<tr><td>{esc(r['label'])}</td><td>{esc(r['symbol'] or r['token'])}</td>"
            f"<td>{esc(r['exit_reason'])}</td><td>{float(r['return_pct']):+.2f}%</td>"
            f"<td>{money(r['pnl_usd'])}</td></tr>" for r in s["closed"]) or "<tr><td colspan='5'>معامله بسته‌شده ثبت نشده است.</td></tr>"
        fired = "".join(f"<tr><td>{esc(t['label'])}</td><td>{esc(t['wallet'])}</td><td>{t['loss_streak']}</td></tr>"
                        for t in s["traders"] if t["status"] == "FIRED") or "<tr><td colspan='3'>تریدر اخراج‌شده‌ای ثبت نشده است.</td></tr>"
        return ("<section id='paper-mirror-ledger' dir='rtl'>"
            "<h3>Smart Wallet &amp; Trader Mirror · PAPER_MIRROR</h3>"
            f"<p>سرمایه پایه: <b>1,000 USDT</b> · Copy Multiplier: <b>0.25x</b> · سقف هر پوزیشن: <b>50 USDT</b> · "
            f"SL: <b>-15%</b> · TP: <b>+45%</b> · FIRE AT <b>2 L</b> · چرخه: <b>5 دقیقه</b></p>"
            f"<p>Realized simulated PnL: <b>{money(s['realized_pnl'])}</b> · Unrealized: <b>{money(s['unrealized_pnl'])}</b></p>"
            "<h4>پوزیشن‌های OPEN</h4><table><thead><tr><th>تریدر</th><th>دارایی</th><th>ورود ← قیمت فعلی</th><th>تخصیص</th><th>بازده</th></tr></thead><tbody>"
            + opens + "</tbody></table><h4>تاریخچه CLOSED</h4><table><thead><tr><th>تریدر</th><th>دارایی</th><th>علت خروج</th><th>بازده</th><th>PnL</th></tr></thead><tbody>"
            + closes + "</tbody></table><h4>FIRE AT 2 L · تریدرهای متوقف‌شده</h4><table><thead><tr><th>تریدر</th><th>شناسه</th><th>باخت پیاپی</th></tr></thead><tbody>"
            + fired + "</tbody></table></section>")
