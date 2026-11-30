"""Free Gradio read-only view over the existing Turso database.

Every database statement issued here is a SELECT. No engine, scheduler,
autopilot, exchange client, or order-submission module is imported.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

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
    candidates = _records(snapshot, ("cycle", "run", "autopilot", "heartbeat", "worker"))
    best = None
    for table, row in candidates:
        stamp = _key(row, "completed_at", "finished_at", "updated_at", "created_at", "timestamp", "started_at")
        if stamp is not None and (best is None or str(stamp) > str(best[1])):
            best = (table, stamp, row)
    if not best:
        return "زمان آخرین چرخه موفق در جداول قابل‌شناسایی پیدا نشد. وضعیت: **نامشخص**"
    table, stamp, row = best
    status = _key(row, "status", "state", "conclusion", "result") or "ثبت‌نشده"
    success = str(status).lower() in {"success", "succeeded", "completed", "ok", "healthy"}
    return (f"آخرین زمان ثبت‌شده: **{_text(stamp)}**\n\n"
            f"جدول: `{table}` · وضعیت خام: **{_text(status)}**\n\n"
            f"تفسیر: **{'موفق' if success else 'موفقیت تأیید نشده'}**. "
            "تأخیر فقط با مقایسه زمان چرخه با زمان فعلی قابل ارزیابی است.")


def _format_trades(snapshot):
    candidates = _records(snapshot, ("trade", "position", "execution", "ledger"))
    rows = [row for _, row in candidates]
    closed = [r for r in rows if str(_key(r, "status", "state", "position_status") or "").lower()
              in {"closed", "fully_closed", "closed_reconciled", "settled"}]
    pnls = []
    for row in closed:
        pnl = _key(row, "netpnl", "realizedpnl", "realized_pnl", "pnl_net", "net_profit")
        try:
            if pnl is not None:
                pnls.append(float(pnl))
        except (TypeError, ValueError):
            pass
    wins = sum(1 for value in pnls if value > 0)
    vetoed = sum(1 for row in rows if str(_key(row, "groq_vetoed", "veto_status", "advisory_status") or "").lower()
                 in {"1", "true", "yes", "groq_veto", "groq_vetoed", "approved_with_groq_veto"})
    if not rows:
        return "رکورد معامله در جداول شناسایی‌شده پیدا نشد؛ اعداد صفر فرض نمی‌شوند."
    win_rate = f"{(wins / len(pnls) * 100):.1f}%" if pnls else "ناموجود"
    net = f"{sum(pnls):+.4f}" if pnls else "ناموجود"
    return (f"- معاملات بسته‌شده قابل‌شناسایی: **{len(closed)}** از هدف ۵۰\n"
            f"- نرخ برد (فقط رکوردهای دارای Net PnL): **{win_rate}**\n"
            f"- Net PnL تجمیعی: **{net}**\n"
            f"- رکوردهای Groq veto قابل‌شناسایی: **{vetoed}**\n\n"
            "این اعداد فقط وقتی معتبرند که جدول/ستون‌های موجود با قرارداد داده حساب Demo منطبق باشند. "
            f"رکوردهای دارای PnL: {len(pnls)}؛ کل رکوردهای نامزد: {len(rows)}.")


def _format_markets(snapshot):
    candidates = _records(snapshot, ("signal", "analysis", "market", "decision", "scan"))
    lines = []
    for symbol in SYMBOLS:
        matched = []
        for table, row in candidates:
            row_symbol = str(_key(row, "symbol", "ticker", "instrument", "market") or "").upper()
            if symbol in row_symbol:
                matched.append((table, row))
        if not matched:
            lines.append(f"- **{symbol}**: داده تحلیلی در جداول شناسایی‌شده موجود نیست.")
            continue
        table, row = matched[-1]
        decision = _key(row, "decision", "signal", "action", "recommendation", "status") or "ثبت‌نشده"
        reason = _key(row, "reason_fa", "reason", "message", "explanation", "reason_en") or "دلیل ثبت نشده"
        lines.append(f"- **{symbol}** — { _text(decision) } · {_text(reason)} · منبع: `{table}`")
    return "\n".join(lines)


def _format_gems(snapshot):
    candidates = _records(snapshot, ("gem", "hunter", "watchlist", "airdrop", "discovery"))
    if not candidates:
        return "رکورد Gem Hunter در جداول قابل‌شناسایی پیدا نشد؛ بودجه ۱۰۰ یورو و شکار برتر از داده ساختگی نمایش داده نمی‌شود."
    lines = []
    budget = None
    for table, row in candidates:
        budget = budget or _key(row, "budget_eur", "watchlist_budget_eur", "capital_eur", "budget")
        name = _key(row, "symbol", "token", "name", "project", "mint")
        score = _key(row, "score", "risk_score", "opportunity_rank", "rank")
        phase = _key(row, "phase", "qualification", "status", "classification")
        if name is not None:
            lines.append(f"- **{_text(name)}** · امتیاز: {_text(score)} · وضعیت: {_text(phase)} · جدول: `{table}`")
    budget_text = f"{_text(budget)} یورو (ثبت‌شده در DB)" if budget is not None else "۱۰۰ یورو (هدف نمایشی؛ مقدار تخصیص‌یافته از DB تأیید نشده)"
    return f"بودجه واچ‌لیست: **{budget_text}**\n\n" + ("\n".join(lines[:20]) if lines else "نامزد دارای نام قابل‌نمایش ثبت نشده است.")


def render_panels(snapshot, now=None):
    now = now or datetime.now(timezone.utc)
    cycle = _format_cycle(snapshot)
    # Warn only when a parseable timestamp exists and is older than 30 minutes.
    for table, stamp, row in _latest_cycle(snapshot):
        age = _age_minutes(stamp, now)
        if age is not None:
            cycle += f"\n\nهشدار تأخیر: **{'بله' if age > 30 else 'خیر'}** · سن چرخه: {age:.0f} دقیقه (آستانه ۳۰ دقیقه)"
            break
    return cycle, _format_trades(snapshot), _format_markets(snapshot), _format_gems(snapshot)


def _latest_cycle(snapshot):
    candidates = _records(snapshot, ("cycle", "run", "autopilot", "heartbeat", "worker"))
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


def build_app():
    import gradio as gr

    with gr.Blocks(title="CRYPTO SUPER RADAR — داشبورد فقط‌خواندنی", theme=gr.themes.Soft()) as demo:
        gr.Markdown("# 📡 CRYPTO SUPER RADAR\n### داشبورد زنده و فقط‌خواندنی · منبع داده: Turso")
        status = gr.Markdown("در حال دریافت داده…")
        with gr.Tab("چرخه و هشدار"):
            cycle = gr.Markdown()
        with gr.Tab("BloFin Demo · کارنامه ۵۰ معامله"):
            trades = gr.Markdown()
        with gr.Tab("۵ بازار"):
            markets = gr.Markdown()
        with gr.Tab("Gem Hunter · واچ‌لیست"):
            gems = gr.Markdown()
        refresh = gr.Button("به‌روزرسانی داده‌ها", variant="primary")

        def refresh_view():
            try:
                panels = load_panels()
                return ("منبع: Turso Cloud · آخرین دریافت: " +
                        datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                        *panels)
            except Exception as exc:
                message = f"اتصال یا خواندن Turso ناموفق است: `{type(exc).__name__}: {exc}`"
                return message, "داده در دسترس نیست؛ مقدار ساختگی نمایش داده نمی‌شود.", message, message

        refresh.click(refresh_view, outputs=[status, cycle, trades, markets, gems])
        demo.load(refresh_view, outputs=[status, cycle, trades, markets, gems], every=60)
    return demo


if __name__ == "__main__":
    build_app().queue().launch(server_name="0.0.0.0", server_port=int(os.getenv("PORT", "7860")))
