"""Independent forward validation journal for research-only radar signals."""
from __future__ import annotations

import html
import json
import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone


HORIZONS = ((1, 2), (4, 4), (24, 12))
SIGNAL_DIRECTIONS = {
    "EARLY_SIGNAL": ("BULLISH_RESEARCH", 1),
    "STRONG_SETUP": ("BULLISH_RESEARCH", 1),
    "POSSIBLE_DUMP": ("BEARISH_RISK", -1),
}


def _utc(value=None):
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _iso(value=None):
    return _utc(value).isoformat(timespec="microseconds")


def _positive_number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (TypeError, ValueError):
        return None


class SignalValidator:
    """Records directional research hypotheses and validates them from later market snapshots.

    No exchange execution, fills, leverage, TP or SL are simulated. The 1% round-trip
    cost is an explicit sensitivity assumption, not a measured fee or slippage value.
    """

    def __init__(self, db_path, round_trip_cost_bps=100):
        self.db_path = str(db_path)
        self.round_trip_cost_bps = max(0.0, float(round_trip_cost_bps))
        self.initialize()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=20)
        db.row_factory = sqlite3.Row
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
            db.execute("""CREATE TABLE IF NOT EXISTS ir_signal_validation_signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chain_id TEXT NOT NULL, token_address TEXT NOT NULL,
                token_symbol TEXT, token_name TEXT, signal_type TEXT NOT NULL,
                expected_direction INTEGER NOT NULL, source_status TEXT NOT NULL,
                entry_price REAL NOT NULL, issued_at TEXT NOT NULL,
                source TEXT NOT NULL, source_timestamp TEXT,
                evidence_json TEXT NOT NULL DEFAULT '{}',
                prediction_version TEXT NOT NULL DEFAULT 'directional-v1'
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS ir_signal_validation_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chain_id TEXT NOT NULL, token_address TEXT NOT NULL,
                price REAL NOT NULL, observed_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'UNKNOWN', source_timestamp TEXT,
                evidence_json TEXT NOT NULL DEFAULT '{}',
                UNIQUE(chain_id, token_address, observed_at)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS ir_signal_validation_outcomes (
                signal_id INTEGER NOT NULL, horizon_hours INTEGER NOT NULL,
                status TEXT NOT NULL, observed_at TEXT, exit_price REAL,
                gross_return_pct REAL, estimated_cost_pct REAL,
                net_directional_return_pct REAL, direction_correct INTEGER,
                PRIMARY KEY(signal_id, horizon_hours),
                FOREIGN KEY(signal_id) REFERENCES ir_signal_validation_signals(id)
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_ir_signal_obs_asset_time ON ir_signal_validation_observations(chain_id,token_address,observed_at)")
            # Additive migrations preserve existing validation history.
            migrations = {
                "ir_signal_validation_signals": {
                    "source_timestamp": "TEXT",
                    "evidence_json": "TEXT NOT NULL DEFAULT '{}'",
                    "prediction_version": "TEXT NOT NULL DEFAULT 'directional-v1'",
                },
                "ir_signal_validation_observations": {
                    "source": "TEXT NOT NULL DEFAULT 'UNKNOWN'",
                    "source_timestamp": "TEXT",
                    "evidence_json": "TEXT NOT NULL DEFAULT '{}'",
                },
            }
            for table, columns in migrations.items():
                existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for column, definition in columns.items():
                    if column not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            db.execute("CREATE INDEX IF NOT EXISTS idx_ir_signal_issued ON ir_signal_validation_signals(issued_at)")

    def record_discoveries(self, rows, observed_at=None):
        """Store every valid price snapshot; create one directional hypothesis per status/asset per 36h."""
        timestamp = _iso(observed_at)
        now = _utc(observed_at)
        created = 0
        observed = 0
        with self.connect() as db:
            for row in rows or []:
                chain = str(row.get("chain_id") or "").strip().lower()
                address = str(row.get("token_address") or "").strip()
                price = _positive_number(row.get("price_usd"))
                if not chain or not address or price is None:
                    continue
                source = str(row.get("source") or "DISCOVERY")
                source_timestamp = row.get("source_timestamp")
                evidence_fields = (
                    "token_symbol", "token_name", "status", "score", "price_usd",
                    "liquidity_usd", "volume_24h_usd", "change_1h_pct",
                    "change_24h_pct", "risk_flags", "risk_flags_json",
                    "pair_address", "pair_url",
                )
                evidence = {key: row.get(key) for key in evidence_fields if key in row}
                evidence_json = json.dumps(evidence, ensure_ascii=False, sort_keys=True, default=str)
                cur = db.execute(
                    """INSERT OR IGNORE INTO ir_signal_validation_observations
                       (chain_id,token_address,price,observed_at,source,source_timestamp,evidence_json)
                       VALUES(?,?,?,?,?,?,?)""",
                    (chain, address, price, timestamp, source, source_timestamp, evidence_json),
                )
                observed += max(0, cur.rowcount)
                signal_spec = SIGNAL_DIRECTIONS.get(str(row.get("status") or ""))
                if signal_spec is None:
                    continue
                signal_type, direction = signal_spec
                cutoff = _iso(now - timedelta(hours=36))
                recent = db.execute(
                    """SELECT id FROM ir_signal_validation_signals
                       WHERE chain_id=? AND token_address=? AND source_status=? AND issued_at>=?
                       ORDER BY issued_at DESC LIMIT 1""",
                    (chain, address, str(row.get("status")), cutoff),
                ).fetchone()
                if recent:
                    continue
                db.execute(
                    """INSERT INTO ir_signal_validation_signals
                       (chain_id,token_address,token_symbol,token_name,signal_type,
                        expected_direction,source_status,entry_price,issued_at,source,
                        source_timestamp,evidence_json,prediction_version)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (chain, address, str(row.get("token_symbol") or "?"),
                     str(row.get("token_name") or ""), signal_type, direction,
                     str(row.get("status")), price, timestamp, source,
                     source_timestamp, evidence_json, "directional-v1"),
                )
                created += 1
        self.evaluate_due(now=now)
        return {"observations_added": observed, "signals_created": created}

    def evaluate_due(self, now=None):
        """Resolve 1h/4h/24h directional outcomes from the first snapshot at/after each horizon."""
        current = _utc(now)
        resolved = 0
        gaps = 0
        with self.connect() as db:
            signals = db.execute("SELECT * FROM ir_signal_validation_signals ORDER BY id").fetchall()
            for signal in signals:
                issued = _utc(signal["issued_at"])
                for horizon, grace_hours in HORIZONS:
                    exists = db.execute(
                        "SELECT status FROM ir_signal_validation_outcomes WHERE signal_id=? AND horizon_hours=?",
                        (signal["id"], horizon),
                    ).fetchone()
                    if exists:
                        continue
                    target = issued + timedelta(hours=horizon)
                    deadline = target + timedelta(hours=grace_hours)
                    observation = db.execute(
                        """SELECT price,observed_at FROM ir_signal_validation_observations
                           WHERE chain_id=? AND token_address=? AND observed_at>=? AND observed_at<=?
                           ORDER BY observed_at LIMIT 1""",
                        (signal["chain_id"], signal["token_address"], _iso(target), _iso(deadline)),
                    ).fetchone()
                    if observation:
                        exit_price = _positive_number(observation["price"])
                        if exit_price is None:
                            continue
                        gross = (exit_price / float(signal["entry_price"]) - 1.0) * 100.0
                        directional_gross = gross * int(signal["expected_direction"])
                        cost_pct = self.round_trip_cost_bps / 100.0
                        net = directional_gross - cost_pct
                        correct = int(directional_gross > 0)
                        db.execute(
                            """INSERT INTO ir_signal_validation_outcomes
                               (signal_id,horizon_hours,status,observed_at,exit_price,gross_return_pct,
                                estimated_cost_pct,net_directional_return_pct,direction_correct)
                               VALUES(?,?, 'VALIDATED',?,?,?,?,?,?)""",
                            (signal["id"], horizon, observation["observed_at"], exit_price,
                             gross, cost_pct, net, correct),
                        )
                        resolved += 1
                    elif current > deadline:
                        db.execute(
                            """INSERT INTO ir_signal_validation_outcomes
                               (signal_id,horizon_hours,status) VALUES(?,?,'DATA_GAP')""",
                            (signal["id"], horizon),
                        )
                        gaps += 1
        return {"resolved": resolved, "data_gaps": gaps}

    def get_pending_assets(self, limit=40, now=None):
        """Return pending assets ordered by next validation deadline and oldest sample."""
        current = _utc(now)
        pending = {}
        with self.connect() as db:
            signals = db.execute(
                "SELECT id,chain_id,token_address,issued_at FROM ir_signal_validation_signals ORDER BY issued_at,id"
            ).fetchall()
            for signal in signals:
                issued = _utc(signal["issued_at"])
                unresolved_targets = []
                for horizon, grace_hours in HORIZONS:
                    outcome = db.execute(
                        "SELECT 1 FROM ir_signal_validation_outcomes WHERE signal_id=? AND horizon_hours=?",
                        (signal["id"], horizon),
                    ).fetchone()
                    target = issued + timedelta(hours=horizon)
                    deadline = target + timedelta(hours=grace_hours)
                    if not outcome and current <= deadline:
                        unresolved_targets.append(target)
                if not unresolved_targets:
                    continue
                key = (signal["chain_id"], signal["token_address"])
                next_target = min(unresolved_targets)
                latest = db.execute(
                    """SELECT MAX(observed_at) FROM ir_signal_validation_observations
                       WHERE chain_id=? AND token_address=?""",
                    key,
                ).fetchone()[0]
                candidate = {
                    "chain_id": key[0],
                    "token_address": key[1],
                    "_next_target": next_target,
                    "_last_observed": _utc(latest) if latest else datetime.min.replace(tzinfo=timezone.utc),
                }
                existing = pending.get(key)
                if existing is None or candidate["_next_target"] < existing["_next_target"]:
                    pending[key] = candidate
        ordered = sorted(
            pending.values(),
            key=lambda item: (item["_next_target"], item["_last_observed"],
                              item["chain_id"], item["token_address"]),
        )
        result = []
        for item in ordered[:max(1, min(int(limit), 100))]:
            result.append({"chain_id": item["chain_id"], "token_address": item["token_address"]})
        return result

    def get_stats(self):
        stats = []
        with self.connect() as db:
            for horizon, _ in HORIZONS:
                rows = db.execute(
                    """SELECT COUNT(*) AS n, SUM(direction_correct) AS wins,
                              AVG(net_directional_return_pct) AS avg_net
                       FROM ir_signal_validation_outcomes
                       WHERE horizon_hours=? AND status='VALIDATED'""",
                    (horizon,),
                ).fetchone()
                total = int(rows["n"] or 0)
                wins = int(rows["wins"] or 0)
                pending = db.execute(
                    """SELECT COUNT(*) FROM ir_signal_validation_signals s
                       WHERE NOT EXISTS (SELECT 1 FROM ir_signal_validation_outcomes o
                         WHERE o.signal_id=s.id AND o.horizon_hours=?)""",
                    (horizon,),
                ).fetchone()[0]
                gaps = db.execute(
                    "SELECT COUNT(*) FROM ir_signal_validation_outcomes WHERE horizon_hours=? AND status='DATA_GAP'",
                    (horizon,),
                ).fetchone()[0]
                stats.append({
                    "horizon_hours": horizon, "validated": total, "wins": wins,
                    "accuracy_pct": (wins / total * 100.0) if total else None,
                    "avg_net_directional_return_pct": rows["avg_net"],
                    "pending": int(pending), "data_gaps": int(gaps),
                })
        return stats

    def get_recent_signals(self, limit=20):
        with self.connect() as db:
            signals = db.execute(
                "SELECT * FROM ir_signal_validation_signals ORDER BY issued_at DESC,id DESC LIMIT ?",
                (max(1, min(int(limit), 100)),),
            ).fetchall()
            result = []
            for signal in signals:
                row = dict(signal)
                outcomes = db.execute(
                    """SELECT horizon_hours,status,gross_return_pct,estimated_cost_pct,
                              net_directional_return_pct,direction_correct
                       FROM ir_signal_validation_outcomes WHERE signal_id=? ORDER BY horizon_hours""",
                    (signal["id"],),
                ).fetchall()
                row["outcomes"] = [dict(item) for item in outcomes]
                result.append(row)
            return result

    def dashboard_html(self):
        stats = self.get_stats()
        signals = self.get_recent_signals(12)
        cards = []
        for item in stats:
            accuracy = "—" if item["accuracy_pct"] is None else f'{item["accuracy_pct"]:.1f}%'
            average = "—" if item["avg_net_directional_return_pct"] is None else f'{item["avg_net_directional_return_pct"]:+.2f}%'
            cards.append(
                "<div class='card'><div class='metric-label'>راست‌آزمایی {} ساعته</div>"
                "<div class='metric-value'>{}</div><div class='muted'>میانگین بازده جهت‌دار خالصِ برآوردی: {}</div>"
                "<div class='muted'>حل‌شده: {} · در انتظار: {} · شکاف داده: {}</div></div>".format(
                    item["horizon_hours"], accuracy, average, item["validated"], item["pending"], item["data_gaps"])
            )
        rows = []
        for signal in signals:
            label = "جهت صعودی پژوهشی" if signal["expected_direction"] > 0 else "ریسک نزولی"
            outcomes = {o["horizon_hours"]: o for o in signal["outcomes"]}
            cells = []
            for horizon, _ in HORIZONS:
                outcome = outcomes.get(horizon)
                if not outcome:
                    value = "در انتظار داده"
                elif outcome["status"] == "DATA_GAP":
                    value = "شکاف داده"
                else:
                    value = f'{outcome["net_directional_return_pct"]:+.2f}% خالصِ برآوردی'
                cells.append(f"<td>{html.escape(value)}</td>")
            rows.append(
                "<tr><td>{}</td><td>{}</td><td dir='ltr'>{:.12g}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td>{}</tr>".format(
                    html.escape(signal["token_symbol"] or "?"),
                    html.escape(label),
                    float(signal["entry_price"]),
                    html.escape(signal["issued_at"][:19].replace("T", " ")),
                    html.escape(signal["source_status"]),
                    html.escape(signal["source"] or "UNKNOWN"),
                    html.escape(str(signal.get("source_timestamp") or "ناموجود")),
                    "".join(cells),
                )
            )
        body = "".join(rows) or "<tr><td colspan='10'>هنوز سیگنال جهت‌دار قابل راست‌آزمایی ثبت نشده است.</td></tr>"
        return (
            "<div class='section-title'>راست‌آزمایی سیگنال‌های پژوهشی</div>"
            "<div class='cards'>" + "".join(cards) + "</div>"
            "<div class='notice' style='margin-top:10px'>دفتر ثبت، زمان جمع‌آوری، منبع و شواهد Snapshot و نسخه فرضیه را نگه می‌دارد. زمان منبع فقط در صورت ارائه توسط Provider ثبت می‌شود. " 
            "ماندگاری پس از Restart به Persistent Storage پیکربندی‌شده برای Space وابسته است و از روی SQLite به‌تنهایی تضمین نمی‌شود.</div>"
            "<div class='notice' style='margin-top:10px'>این موتور فقط جهت سیگنال را در افق‌های ۱، ۴ و ۲۴ ساعت می‌سنجد؛ "
            "TP/SL، اجرای سفارش و قیمت Fill شبیه‌سازی نمی‌شود. هزینه رفت‌وبرگشت فرضی {:.2f}% است و کارمزد/لغزش واقعی هر توکن نیست. "
            "فقط Snapshotهای ثبت‌شده در زمان اسکن ارزیابی می‌شوند؛ وقفه اسکن می‌تواند شکاف داده بسازد.</div>"
            "<div class='table-wrap' style='margin-top:10px'><table><thead><tr>"
            "<th>نماد</th><th>نوع فرضیه</th><th>قیمت مبنا</th><th>زمان صدور UTC</th><th>وضعیت</th>"
            "<th>منبع داده</th><th>زمان منبع UTC</th><th>۱ ساعت</th><th>۴ ساعت</th><th>۲۴ ساعت</th></tr></thead><tbody>{}</tbody></table></div>"
        ).format(self.round_trip_cost_bps / 100.0, body)
