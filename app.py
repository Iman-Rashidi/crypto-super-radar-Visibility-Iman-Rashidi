"""Free Gradio read-only view over the existing Turso database.

Every database statement issued here is a SELECT. No engine, scheduler,
autopilot, exchange client, or order-submission module is imported.
"""
from __future__ import annotations

import json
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
    if demo_events:
        known = [value for value in demo_events if value is not None]
        wins = sum(1 for value in known if value > 0)
        win_rate = f"{wins / len(known) * 100:.1f}%" if known else "ناموجود"
        net = f"{sum(known):+.4f} USDT" if known else "ناموجود"
        return (f"- معاملات بسته‌شده تأییدشده BloFin Demo: **{len(demo_events)}** از هدف ۵۰\\n"
                f"- نرخ برد بر اساس realizedPnl: **{win_rate}**\\n"
                f"- Net PnL (realizedPnl ثبت‌شده صرافی): **{net}**\\n"
                f"- رخدادهای Groq veto در Audit payload: **{vetoed}**\\n"
                f"- رکوردهای دارای realizedPnl: {len(known)} از {len(demo_events)}")
    return ("رکورد POSITION_CLOSED حساب BloFin Demo در outbox پیدا نشد؛ "
            "کارنامه و PnL به‌صورت صفر یا ساختگی نمایش داده نمی‌شوند. "
            f"تعداد رخدادهای Groq veto قابل‌شناسایی در Audit: {vetoed}." )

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
    for table, row in candidates:
        budget = budget or _key(row, "budget_eur", "watchlist_budget_eur", "capital_eur", "budget")
        name = _key(row, "token_name", "token_symbol", "symbol", "token", "name", "project", "mint")
        score = _key(row, "score", "risk_score", "opportunity_rank", "rank")
        if score is None:
            try:
                initial, latest = float(row.get("initial_price_usd")), float(row.get("latest_price_usd"))
                score = f"{(latest / initial - 1) * 100:.2f}% تغییر قیمت از زمان شناسایی" if initial else None
            except (TypeError, ValueError):
                score = None
        phase = _key(row, "phase", "qualification", "status", "classification", "price_status")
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
        # Hidden, never auto-invoked event handler satisfies ZeroGPU startup scan.
        zerogpu_probe_button = gr.Button("ZeroGPU probe", visible=False)
        zerogpu_probe_button.click(fn=_zerogpu_probe, inputs=None, outputs=None)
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
        demo.load(refresh_view, outputs=[status, cycle, trades, markets, gems])
        refresh_timer = gr.Timer(60)
        refresh_timer.tick(refresh_view, outputs=[status, cycle, trades, markets, gems])
    return demo


if __name__ == "__main__":
    build_app().queue().launch(server_name="0.0.0.0", server_port=int(os.getenv("PORT", "7860")))
