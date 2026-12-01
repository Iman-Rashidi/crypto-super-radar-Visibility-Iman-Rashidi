"""Free Gradio read-only view over the existing Turso database.

Every database statement issued here is a SELECT. No engine, scheduler,
autopilot, exchange client, or order-submission module is imported.
"""
from __future__ import annotations

import json
import html
import os
from datetime import datetime, timezone
from typing import Any

# Hugging Face ZeroGPU requires a decorated Gradio event handler at startup.
# The package is supplied by the Hugging Face Gradio Space runtime; keep offline
# tests importable when that platform package is not installed.
try:
    import spaces
except ImportError:  # pragma: no cover - exercised in the offline test environment
    spaces = None


if spaces is not None:
    @spaces.GPU(duration=1)
    def _zerogpu_probe():
        """No-op handler: registers ZeroGPU without doing GPU work."""
        return "ZeroGPU handler registered"
else:
    def _zerogpu_probe():
        return "ZeroGPU package unavailable outside Hugging Face Spaces"

SYMBOLS = ("BTC", "ETH", "SOL", "XRP", "LINK")
MAX_ROWS_PER_TABLE = 500


def _safe_name(value: str) -> str:
    if not value.replace("_", "").isalnum():
        raise ValueError("Unsafe SQL identifier")
    return '"' + value.replace('"', '""') + '"'


def _rows(connection, sql: str, parameters=()):
    statement = sql.lstrip().lower()
    if not statement.startswith("select"):
        raise ValueError("Read-only dashboard accepts SELECT statements only")
    cursor = connection.execute(sql, parameters)
    names = [item[0] for item in (getattr(cursor, "description", None) or [])]
    result = []
    for row in cursor.fetchall():
        if isinstance(row, dict):
            result.append(dict(row))
        elif hasattr(row, "keys"):
            result.append({key: row[key] for key in row.keys()})
        else:
            result.append(dict(zip(names, row)))
    return result


def _load_database_snapshot(connection) -> dict[str, list[dict[str, Any]]]:
    """Discover available tables without assuming a migration/schema version."""
    tables = _rows(
        connection,
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name",
    )
    snapshot = {}
    for item in tables:
        name = str(item.get("name", ""))
        if not name:
            continue
        rows = _rows(connection, f"SELECT * FROM {_safe_name(name)} LIMIT ?", (MAX_ROWS_PER_TABLE,))
        if rows:
            snapshot[name] = rows
    return snapshot


def _key(row: dict, *names: str):
    normalized = {str(k).lower().replace("_", "").replace("-", ""): v for k, v in row.items()}
    for name in names:
        key = name.lower().replace("_", "").replace("-", "")
        if key in normalized and normalized[key] not in (None, ""):
            return normalized[key]
    return None


def _text(value: Any) -> str:
    if value is None:
        return "ناموجود"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _records(snapshot, keywords):
    found = []
    for table, rows in snapshot.items():
        if any(word in table.lower() for word in keywords):
            found.extend((table, row) for row in rows)
    return found


def _format_cycle(snapshot):
    candidates = _records(snapshot, ("cycle", "run", "autopilot", "heartbeat", "worker", "audit", "outbox"))
    best = None
    for table, row in candidates:
        stamp = _key(row, "completed_at", "finished_at", "updated_at", "created_at", "timestamp", "started_at")
        if stamp is not None and (best is None or str(stamp) > str(best[1])):
            best = (table, stamp, row)
    if not best:
        return "زمان آخرین چرخه موفق در جداول قابل‌شناسایی پیدا نشد. وضعیت: **نامشخص**"
    table, stamp, row = best
    status = _key(row, "status", "state", "conclusion", "result", "event_key", "phase") or "ثبت‌نشده"
    success = str(status).lower() in {"success", "succeeded", "completed", "ok", "healthy"}
    return (f"آخرین زمان ثبت‌شده: **{_text(stamp)}**\n\n"
            f"جدول: `{table}` · وضعیت خام: **{_text(status)}**\n\n"
            f"تفسیر: **{'موفق' if success else 'موفقیت تأیید نشده'}**. "
            "تأخیر فقط با مقایسه زمان چرخه با زمان فعلی قابل ارزیابی است.")


def _format_trades(snapshot):
    """Prefer the canonical BloFin Demo POSITION_CLOSED events, never paper trades."""
    demo_events = []
    outbox = snapshot.get("csr_notion_event_outbox", [])
    for row in outbox:
        try:
            event = json.loads(row.get("payload_json") or "{}")
        except (TypeError, ValueError):
            continue
        if str(event.get("actor", "")).lower() == "blofin demo" and event.get("event_type") == "POSITION_CLOSED":
            details = event.get("details") or {}
            if isinstance(details, str):
                try:
                    details = json.loads(details)
                except ValueError:
                    details = {}
            pnl = details.get("realizedPnl") if isinstance(details, dict) else None
            try:
                demo_events.append(float(pnl))
            except (TypeError, ValueError):
                demo_events.append(None)

    audit_text = " ".join(str(row.get("payload_json", "")) for row in snapshot.get("csr_challenge1_audit_events", []))
    vetoed = audit_text.lower().count("groq_veto")
    orders = snapshot.get("blofin_demo_orders", [])
    closed_orders = [
        row for row in orders
        if str(_key(row, "status") or "").upper() == "CLOSED"
        and _key(row, "outcome_recorded_at") is not None
    ]
    closed_count = len(closed_orders) if closed_orders else len(demo_events)
    if demo_events or closed_orders:
        known = [value for value in demo_events if value is not None]
        wins = sum(1 for value in known if value > 0)
        win_rate = f"{wins / len(known) * 100:.1f}%" if known else "ناموجود"
        net = f"{sum(known):+.4f} USDT" if known else "ناموجود"
        return (f"- معاملات بسته‌شده تأییدشده BloFin Demo: **{closed_count}** از هدف ۵۰\\n"
                f"- نرخ برد بر اساس realizedPnl: **{win_rate}**\\n"
                f"- Net PnL (realizedPnl ثبت‌شده صرافی): **{net}**\\n"
                f"- رخدادهای Groq veto در Audit payload: **{vetoed}**\\n"
                f"- رکوردهای دارای realizedPnl: {len(known)} از {len(demo_events)}\\n"
                "- منبع شمارش بسته‌ها: دفتر سفارش‌های BloFin Demo؛ PnL فقط از رخدادهای دارای realizedPnl.")
    return ("رکورد بسته‌شده BloFin Demo با شواهد کافی پیدا نشد؛ "
            "کارنامه و PnL به‌صورت صفر یا ساختگی نمایش داده نمی‌شوند. "
            f"تعداد رخدادهای Groq veto قابل‌شناسایی در Audit: {vetoed}." )

def _format_open_positions(snapshot):
    """Show only positions represented by filled Demo ledger rows with an exchange position ID."""
    orders = snapshot.get("blofin_demo_orders")
    if orders is None:
        return "جدول دفتر سفارش‌های BloFin Demo در snapshot موجود نیست؛ وضعیت پوزیشن‌ها **نامشخص** است."
    active = []
    for row in orders:
        status = str(_key(row, "status") or "").upper()
        position_id = _key(row, "position_id")
        filled_size = _key(row, "filled_size")
        if status not in {"FILLED", "PARTIALLY_FILLED"} or not position_id or not filled_size:
            continue
        if _key(row, "outcome_recorded_at") is not None:
            continue
        try:
            if float(filled_size) <= 0:
                continue
        except (TypeError, ValueError):
            continue
        active.append(row)
    if not active:
        return "هیچ پوزیشن بازِ دارای Fill و شناسه صرافی در دفتر Demo ثبت نشده است."
    lines = []
    for row in sorted(active, key=lambda x: str(_key(x, "updated_at", "created_at") or ""), reverse=True):
        instrument = _text(_key(row, "instrument_id") or "نامشخص")
        side = _text(_key(row, "side") or "نامشخص").upper()
        entry = _text(_key(row, "entry_price"))
        size = _text(_key(row, "filled_size"))
        stop = _text(_key(row, "stop_loss"))
        target = _text(_key(row, "take_profit"))
        pid = _text(_key(row, "position_id"))
        lines.append(f"- **{instrument}** · سمت: {side} · ورود: {entry} · حجم Fill: {size} · SL: {stop} · TP: {target} · شناسه: `{pid}`")
    return "\n".join(lines)


def _format_markets(snapshot):
    candidates = _records(snapshot, ("signal", "analysis", "market", "decision", "scan", "audit"))
    lines = []
    for symbol in SYMBOLS:
        matched = []
        for table, row in candidates:
            source = dict(row)
            raw = row.get("payload_json")
            if raw:
                try:
                    payload = json.loads(raw) if isinstance(raw, str) else raw
                    if isinstance(payload, dict):
                        source.update(payload)
                        details = payload.get("details")
                        if isinstance(details, str):
                            try:
                                details = json.loads(details)
                            except ValueError:
                                details = {}
                        if isinstance(details, dict):
                            source.update(details)
                except (TypeError, ValueError):
                    pass
            row_symbol = str(_key(source, "symbol", "ticker", "instrument", "market", "instrument_id") or "").upper()
            if symbol in row_symbol:
                matched.append((table, source))
        if not matched:
            lines.append(f"- **{symbol}**: داده تحلیلی در جداول شناسایی‌شده موجود نیست.")
            continue
        table, row = matched[-1]
        decision = _key(row, "decision", "signal", "action", "recommendation", "status", "ai_decision", "event_key") or "ثبت‌نشده"
        reason = _key(row, "reason_fa", "reason", "message", "explanation", "reason_en") or "دلیل ثبت نشده"
        lines.append(f"- **{symbol}** — {_text(decision)} · {_text(reason)} · منبع: `{table}`")
    return "\n".join(lines)


def _format_gems(snapshot):
    candidates = _records(snapshot, ("gem", "hunter", "watchlist", "airdrop", "discovery"))
    if not candidates:
        return "رکورد Gem Hunter در جداول قابل‌شناسایی پیدا نشد؛ بودجه ۱۰۰ یورو و شکار برتر از داده ساختگی نمایش داده نمی‌شود."
    lines = []
    budget = None
    entries = []
    for table, row in candidates:
        budget = budget or _key(row, "budget_eur", "watchlist_budget_eur", "capital_eur", "budget")
        name = _key(row, "token_name", "token_symbol", "symbol", "token", "name", "project", "mint")
        if name is None:
            continue
        score = _key(row, "score", "risk_score", "opportunity_rank", "rank")
        phase = _key(row, "phase", "qualification", "status", "classification", "price_status") or "UNKNOWN"
        stamp = _key(row, "discovered_at", "created_at", "updated_at", "timestamp", "first_seen_at") or ""
        change = _key(row, "price_change_pct", "change_pct", "change_24h", "price_change_24h")
        if change is None:
            try:
                initial = float(_key(row, "initial_price_usd", "initial_price"))
                latest = float(_key(row, "latest_price_usd", "current_price_usd", "price_usd"))
                change = ((latest / initial) - 1) * 100 if initial else None
            except (TypeError, ValueError):
                change = None
        try:
            change_text = f"{float(str(change).replace('%', '').replace(',', '')):+.2f}%" if change is not None else "ناموجود"
        except (TypeError, ValueError):
            change_text = "ناموجود"
        entries.append((str(stamp), name, change_text, score, phase, table))
    entries.sort(key=lambda item: item[0], reverse=True)
    for _, name, change_text, score, phase, table in entries:
        lines.append(f"- **{_text(name)}** · تغییر قیمت: {change_text} · امتیاز: {_text(score)} · وضعیت: {_text(phase)} · جدول: `{table}`")
    budget_text = f"{_text(budget)} یورو (ثبت‌شده در DB)" if budget is not None else "۱۰۰ یورو (هدف نمایشی؛ مقدار تخصیص‌یافته از DB تأیید نشده)"
    return f"بودجه واچ‌لیست: **{budget_text}**\n\n" + ("\n".join(lines[:50]) if lines else "نامزد دارای نام قابل‌نمایش ثبت نشده است.")


def render_panels(snapshot, now=None):
    now = now or datetime.now(timezone.utc)
    cycle = _format_cycle(snapshot)
    # Warn only when a parseable timestamp exists and is older than 30 minutes.
    for table, stamp, row in _latest_cycle(snapshot):
        age = _age_minutes(stamp, now)
        if age is not None:
            cycle += f"\n\nهشدار تأخیر: **{'بله' if age > 30 else 'خیر'}** · سن چرخه: {age:.0f} دقیقه (آستانه ۳۰ دقیقه)"
            break
    return cycle, _format_trades(snapshot), _format_markets(snapshot), _format_gems(snapshot), _format_open_positions(snapshot)


def _latest_cycle(snapshot):
    candidates = _records(snapshot, ("cycle", "run", "autopilot", "heartbeat", "worker", "audit", "outbox"))
    valid = []
    for table, row in candidates:
        stamp = _key(row, "completed_at", "finished_at", "updated_at", "created_at", "timestamp", "started_at")
        if stamp is not None:
            valid.append((table, stamp, row))
    return sorted(valid, key=lambda item: str(item[1]), reverse=True)[:1]


def _age_minutes(value, now):
    try:
        text = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (now - parsed.astimezone(timezone.utc)).total_seconds() / 60)
    except (TypeError, ValueError):
        return None


def load_panels(connection_factory=None):
    """Read live Turso data; injectable factory keeps unit tests fully offline."""
    if connection_factory is None:
        from crypto_super_radar.database import connect_database
        connection_factory = connect_database
    connection = connection_factory()
    try:
        snapshot = _load_database_snapshot(connection)
        return render_panels(snapshot)
    finally:
        close = getattr(connection, "close", None)
        if callable(close):
            close()


def _render_dashboard(panels, db_status="UNKNOWN"):
    cycle, trades, markets, gems, open_positions = panels
    def safe(value):
        return html.escape(str(value), quote=True)
    import re
    def metric(pattern):
        found = re.search(pattern, trades, flags=re.IGNORECASE)
        return safe(found.group(1).replace("**", "")) if found else "ناموجود"
    count = metric(r"معاملات بسته‌شده تأییدشده BloFin Demo:\s*\*\*(.*?)\*\*")
    win = metric(r"نرخ برد بر اساس realizedPnl:\s*\*\*(.*?)\*\*")
    net = metric(r"Net PnL \(realizedPnl ثبت‌شده صرافی\):\s*\*\*(.*?)\*\*")
    veto = metric(r"رخدادهای Groq veto در Audit payload:\s*\*\*(.*?)\*\*")
    open_count = ("نامشخص" if open_positions.startswith("جدول دفتر") else ("۰" if open_positions.startswith("هیچ پوزیشن") else str(len([line for line in open_positions.splitlines() if line.strip()]))))
    if count == "ناموجود":
        count = "۰ / ۵۰"
    else:
        count = count.replace(" از هدف ۵۰", " / ۵۰")
    match_count = re.search(r"\d+", count)
    progress = min(100, int(match_count.group()) * 2) if match_count else 0
    market_items = []
    for line in markets.splitlines():
        match = re.search(r"\*\*(BTC|ETH|SOL|XRP|LINK)\*\*\s*[—:-]?\s*(.*)", line)
        if not match:
            continue
        symbol, detail = match.groups()
        decision = next((name for name in ("LONG", "SHORT", "NO_TRADE") if name in detail.upper()), "NO_TRADE")
        tone = "green" if decision == "LONG" else ("red" if decision == "SHORT" else "yellow")
        label = "بدون معامله" if decision == "NO_TRADE" else decision
        market_items.append('<article class="market"><div class="market-head"><bdi dir="ltr">' + safe(symbol) + '</bdi><span class="badge ' + tone + '">' + label + '</span></div><p>' + safe(detail) + '</p></article>')
    if not market_items:
        market_items.append('<div class="market">داده بازارها موجود نیست.</div>')
    active_rows, archived_rows = [], []
    budget_line = gems.splitlines()[0] if gems.splitlines() else ""
    for line in gems.splitlines()[1:]:
        match = re.search(r"- \*\*(.*?)\*\* · تغییر قیمت: (.*?) · امتیاز: (.*?) · وضعیت: (.*?) · جدول:", line)
        if not match:
            continue
        name, change, score, state = match.groups()
        price_tone = "green" if change.startswith("+") else ("red" if change.startswith("-") else "muted")
        row_html = '<tr><td><strong>' + safe(name) + '</strong><small>امتیاز: ' + safe(score) + '</small></td><td><bdi dir="ltr" class="' + price_tone + '">' + safe(change) + '</bdi></td><td>' + safe(state) + '</td></tr>'
        if "ARCHIVED" in state.upper():
            archived_rows.append(row_html)
        elif any(flag in state.upper() for flag in ("ACTIVE", "NEW", "QUALIFIED", "WATCH")):
            active_rows.append(row_html)
    table_head = '<table><thead><tr><th>نام دارایی</th><th>تغییر قیمت</th><th>وضعیت</th></tr></thead><tbody>'
    active_table = table_head + ''.join(active_rows[:50]) + '</tbody></table>' if active_rows else '<div class="empty">نامزد ACTIVE یا جدید ثبت نشده است.</div>'
    archived_table = table_head + ''.join(archived_rows[:100]) + '</tbody></table>' if archived_rows else '<div class="empty">مورد ARCHIVED ثبت نشده است.</div>'
    gem_table = '<div class="sub">' + safe(budget_line) + '</div>' + active_table + '<details style="margin-top:12px"><summary>موارد ARCHIVED (' + str(len(archived_rows)) + ')</summary>' + archived_table + '</details>'
    pnl_tone = "green" if net.startswith("+") else ("red" if net.startswith("-") else "muted")
    cycle_ok = "تفسیر: **موفق**" in cycle
    cycle_label = "چرخه موفق" if cycle_ok else "نیازمند بررسی"
    cycle_tone = "green" if cycle_ok else "yellow"
    db_state = str(db_status or "UNKNOWN").upper()
    db_tone = "green" if db_state == "CONNECTED" else ("red" if db_state == "DISCONNECTED" else "yellow")
    db_label = {"CONNECTED": "● TURSO CONNECTED", "DISCONNECTED": "● TURSO DISCONNECTED"}.get(db_state, "● TURSO: در حال بررسی")
    page = '''
<style>
@import url('https://fonts.googleapis.com/css2?family=Vazirmatn:wght@400;500;600;700;800&display=swap');
.csr{direction:rtl;text-align:right;background:#0b1120;color:#e5edf8;padding:20px;border-radius:20px;font-family:Vazirmatn,Tahoma,Arial,sans-serif;line-height:1.8}
.csr *{box-sizing:border-box}.head{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px}
h1{font-size:22px;margin:0}.sub{color:#94a3b8;font-size:12px}.section{font-size:15px;font-weight:700;margin:22px 0 10px;border-right:4px solid #38bdf8;padding-right:10px}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.card{background:linear-gradient(145deg,#142139,#101a2d);border:1px solid #1e293b;border-radius:15px;padding:16px;min-width:0;overflow-wrap:anywhere}
.stats{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px}.stat{background:#111d33;border:1px solid #263449;border-radius:14px;padding:14px;min-width:0}.label{font-size:11px;color:#94a3b8}.value{font-size:17px;font-weight:800;margin-top:6px;overflow-wrap:anywhere}
.progress{height:8px;background:#29384f;border-radius:20px;margin-top:12px;overflow:hidden;direction:ltr}.bar{height:100%;background:linear-gradient(90deg,#06b6d4,#22c55e)}
.badge{font-size:10px;border-radius:30px;padding:3px 9px;font-weight:700}.green{color:#4ade80}.red{color:#fb7185}.yellow{color:#fbbf24}.muted{color:#94a3b8}.badge.green{background:#052e24;border:1px solid #166534}.badge.red{background:#3b101b;border:1px solid #9f1239}.badge.yellow{background:#3a2a08;border:1px solid #854d0e}.market-head{display:flex;justify-content:space-between;align-items:center;gap:8px}.market p{color:#cbd5e1;font-size:11px;overflow-wrap:anywhere;min-height:42px}
.markets{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px}.market{background:#111d33;border:1px solid #263449;border-radius:13px;padding:12px;font-size:12px;overflow-wrap:anywhere}
table{width:100%;border-collapse:collapse}td{padding:10px;border-bottom:1px solid #263449;font-size:12px;color:#cbd5e1}
.empty{padding:14px;color:#94a3b8;text-align:center}.foot{margin-top:18px;border-top:1px solid #1e293b;padding-top:12px;color:#64748b;font-size:10px}
@media(max-width:850px){.markets{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:560px){.csr{padding:12px}.stats{grid-template-columns:repeat(2,minmax(0,1fr))}.markets{grid-template-columns:1fr}h1{font-size:18px}.value{font-size:15px}}
/* Explicit contrast rules: prevent Gradio/browser theme inheritance from dimming dashboard text. */
.csr{color-scheme:dark!important;background:#0b1120!important;color:#f8fafc!important}
.csr .card,.csr .card *,.csr .stat,.csr .stat *,.csr .market,.csr .market *{color:#f8fafc!important}
.csr .card *{color:#f8fafc!important}
.csr .card .sub,.csr .stat .label,.csr .card .label,.csr .market p,.csr td,.csr .foot{color:#e2e8f0!important}
.csr h1,.csr .section,.csr .head,.csr .card,.csr .stat,.csr .market,
.csr .market-head,.csr strong,.csr b,.csr summary{color:#f8fafc!important}
.csr .sub,.csr .label,.csr .empty{color:#cbd5e1!important}
.csr .value{color:#f8fafc!important}
.csr .market p,.csr td{color:#e2e8f0!important}
.csr th{color:#f8fafc!important;background:#1e293b!important}
.csr .green{color:#4ade80!important}.csr .red{color:#fb7185!important}
.csr .yellow{color:#fbbf24!important}.csr .muted{color:#cbd5e1!important}
.csr .card{background:#142139!important;border-color:#334155!important}
.csr .stat,.csr .market{background:#17263f!important;border-color:#3b4b63!important}
.csr table{background:#111d33!important}
.csr td{border-bottom-color:#334155!important}
.csr a{color:#7dd3fc!important;text-decoration:underline}
.csr .foot{color:#94a3b8!important;border-top-color:#334155!important}
@media(max-width:560px){.csr .section{font-size:15px!important}.csr .value{font-size:16px!important}}

/* Light, high-contrast palette for the embedded trading dashboard. */
.csr{color-scheme:light!important;background:#ffffff!important;color:#0f172a!important;border:1px solid #e2e8f0}
.csr .card,.csr .card *,.csr .stat,.csr .stat *,.csr .market,.csr .market *{color:#0f172a!important}
.csr .card{background:#f8fafc!important;border-color:#cbd5e1!important}
.csr .stat,.csr .market{background:#ffffff!important;border-color:#cbd5e1!important}
.csr .card .sub,.csr .stat .label,.csr .card .label,.csr .market p,.csr td,.csr .foot{color:#475569!important}
.csr .sub,.csr .label,.csr .empty{color:#475569!important}
.csr .value,.csr h1,.csr .section,.csr .head,.csr .market-head,.csr strong,.csr b,.csr summary{color:#0f172a!important}
.csr .green{color:#15803d!important}.csr .red{color:#be123c!important}.csr .yellow{color:#a16207!important}.csr .muted{color:#64748b!important}
.csr .badge.green{background:#dcfce7!important;border-color:#86efac!important}.csr .badge.red{background:#ffe4e6!important;border-color:#fda4af!important}.csr .badge.yellow{background:#fef3c7!important;border-color:#fcd34d!important}
.csr table{background:#ffffff!important}.csr th{color:#0f172a!important;background:#e2e8f0!important}.csr td{border-bottom-color:#e2e8f0!important}
.csr .foot{color:#64748b!important;border-top-color:#e2e8f0!important}

</style>
<div class="csr" dir="rtl" lang="fa">
<div class="head"><div><h1>◈ CRYPTO SUPER RADAR</h1><div class="sub">داشبورد نظارتی زنده · فقط‌خواندنی · Turso Cloud</div></div><span class="badge __DB_TONE__">__DB_LABEL__</span></div>
<div class="section">وضعیت چرخه و سلامت ربات</div><div class="grid"><div class="card"><span class="badge __CYCLE_TONE__">__CYCLE_LABEL__</span><p class="sub">وضعیت چرخه از رکورد دیتابیس</p></div><div class="card">__CYCLE__</div></div>
<div class="section">کارنامه BloFin Demo · CHALLENGE_1_V2</div>
<div class="stats">
<div class="stat"><div class="label">معاملات بسته‌شده از هدف ۵۰</div><div class="value" dir="ltr"><bdi>__COUNT__</bdi></div><div class="progress"><div class="bar" style="width:__PROGRESS__%"></div></div></div>
<div class="stat"><div class="label">Win Rate</div><div class="value" dir="ltr"><bdi>__WIN__</bdi></div></div>
<div class="stat"><div class="label">Net PnL</div><div class="value __PNL_TONE__" dir="ltr"><bdi>__NET__</bdi></div></div>
<div class="stat"><div class="label">Groq Vetoed</div><div class="value" dir="ltr"><bdi>__VETO__</bdi></div></div>
<div class="stat"><div class="label">پوزیشن‌های باز در دفتر Demo</div><div class="value" dir="ltr"><bdi>__OPEN_COUNT__</bdi></div></div>
</div>
<div class="section">پوزیشن‌های باز · دفتر Demo</div><div class="card">__OPEN_POSITIONS__</div>
<div class="section">تحلیل پنج بازار اصلی</div><div class="markets">__MARKETS__</div>
<div class="section">Gem Hunter · واچ‌لیست پژوهشی ۱۰۰ یورویی</div><div class="card"><div class="sub">معیار پژوهشی؛ بدون خرید یا تخصیص سرمایه</div>__GEMS__</div>
<div class="foot">به‌روزرسانی خودکار هر ۶۰ ثانیه · رابط فقط‌خواندنی</div>
</div>
'''
    replacements = {
        "__CYCLE_TONE__": cycle_tone,
        "__DB_TONE__": db_tone,
        "__DB_LABEL__": safe(db_label),
        "__CYCLE_LABEL__": safe(cycle_label),
        "__CYCLE__": safe(cycle),
        "__COUNT__": count,
        "__PROGRESS__": str(progress),
        "__WIN__": win,
        "__NET__": net,
        "__PNL_TONE__": pnl_tone,
        "__VETO__": veto,
        "__OPEN_COUNT__": open_count,
        "__OPEN_POSITIONS__": safe(open_positions),
        "__MARKETS__": "".join(market_items),
        "__GEMS__": gem_table,
    }
    for key, value in replacements.items():
        page = page.replace(key, value)
    return page


def build_app():
    import gradio as gr
    from independent_radar.app import render_independent_radar_tab
    from crypto_super_radar.dashboard_elliott import render_elliott_tab

    css = "body,.gradio-container{background:#ffffff!important;color:#0f172a!important;direction:rtl!important;text-align:right!important}.gradio-container{max-width:1440px!important;margin:auto!important}footer{display:none!important}.gradio-container [role=tablist]{display:flex!important;position:sticky!important;top:0!important;z-index:30!important;background:#ffffff!important;border-bottom:1px solid #cbd5e1!important;padding:8px 12px!important;gap:8px!important}.gradio-container [role=tab]{color:#334155!important;background:#f1f5f9!important;border:1px solid #cbd5e1!important;border-radius:10px 10px 0 0!important;font-weight:800!important}.gradio-container [role=tab][aria-selected=true]{color:#0f172a!important;background:#dbeafe!important;border-color:#60a5fa!important}"
    with gr.Blocks(title="CRYPTO SUPER RADAR — داشبورد + Independent Radar", css=css, theme=gr.themes.Base()) as demo:
        with gr.Tabs():
            with gr.Tab("📊 داشبورد نظارتی · Turso"):
                status = gr.Markdown("در حال دریافت داده از Turso…")
                dashboard = gr.HTML(value=_render_dashboard(render_panels({}), "CONNECTING"), elem_id="csr-dashboard")
                # Hidden, never auto-invoked event handler satisfies ZeroGPU startup scan.
                zerogpu_probe_button = gr.Button("ZeroGPU probe", visible=False)
                zerogpu_probe_button.click(fn=_zerogpu_probe, inputs=None, outputs=None)
                refresh = gr.Button("به‌روزرسانی داده‌ها", variant="primary")

                def refresh_view():
                    try:
                        panels = load_panels()
                        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                        return f"**Turso Cloud: CONNECTED** · آخرین دریافت: {stamp} · فقط‌خواندنی", _render_dashboard(panels, "CONNECTED")
                    except Exception as exc:
                        message = f"اتصال یا خواندن Turso ناموفق است: {type(exc).__name__}: {exc}"
                        return message, _render_dashboard(render_panels({}), "DISCONNECTED")

                refresh.click(refresh_view, outputs=[status, dashboard])
                demo.load(refresh_view, outputs=[status, dashboard])
                refresh_timer = gr.Timer(60)
                refresh_timer.tick(refresh_view, outputs=[status, dashboard])
            render_independent_radar_tab()
            render_elliott_tab()
    return demo


if __name__ == "__main__":
    build_app().queue().launch(server_name="0.0.0.0", server_port=int(os.getenv("PORT", "7860")))
