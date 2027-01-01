"""Scheduled Challenge 1 V2 Demo autopilot with guarded entry and exit managers."""
from __future__ import annotations
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import logging
import hashlib
import json
import os
import re
import uuid
from collections.abc import Mapping
from typing import Any

from .ai_second_opinion import GROQ_DEFAULT_MODEL, GROQ_FALLBACK_MODEL, GROQ_ALLOWED_MODELS
from .position_manager import PositionManager, ActionType
from .trader_personality_lab import evaluate_alpha_observation, rank_alpha_opportunity
from .alpha_learning import alpha_experience_id, record_alpha_decision, record_alpha_outcome, alpha_learning_context
from .demo_learning_gate import evaluate_executor_gate

SYMBOLS = ("BTC-USDT", "ETH-USDT", "SOL-USDT", "XRP-USDT", "LINK-USDT")
TABLE = "challenge1_v2_autopilot_cycles"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _enabled(value: Any) -> bool:
    return str(value or "").strip().lower() == "true"



def _four_hour_bucket(now: datetime | None = None) -> str:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    bucket_hour = (current.hour // 4) * 4
    return current.replace(hour=bucket_hour, minute=0, second=0, microsecond=0).strftime("%Y%m%dT%H")


def _summary_rows(value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        value = value.get("data", value)
        if isinstance(value, Mapping):
            value = [value]
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def send_four_hour_telegram_summary(
    client: Any, connection: Any, *, cycle: Mapping[str, Any], notifier: Any,
) -> str:
    """Send one Turso-idempotent Persian operational summary per four-hour UTC bucket."""
    if notifier is None or not callable(getattr(notifier, "send_once", None)):
        return "NOT_CONFIGURED"
    bucket = _four_hour_bucket()
    event_key = f"challenge1-v2-summary:{bucket}"
    open_positions: list[Mapping[str, Any]] = []
    positions_error = None
    try:
        open_positions = [
            row for row in _summary_rows(client.get_positions())
            if abs(float(row.get("pos") or row.get("positionSize") or row.get("availPos") or 0)) > 0
        ]
    except Exception as exc:
        positions_error = type(exc).__name__

    def _num(value: Any) -> float:
        try:
            number = float(value)
            return number if number == number and abs(number) != float("inf") else 0.0
        except (TypeError, ValueError, OverflowError):
            return 0.0

    floating = sum(_num(row.get("upl", row.get("unrealizedPnl", row.get("unrealized_pnl"))))
                   for row in open_positions)
    closed_count, realized_net = 0, 0.0
    try:
        row = connection.execute(
            "SELECT COUNT(*) FROM blofin_demo_orders WHERE status='CLOSED'"
        ).fetchone()
        closed_count = int(row[0] or 0) if row else 0
        events = connection.execute(
            "SELECT payload_json FROM blofin_demo_execution_events "
            "WHERE event_type='OUTCOME_RECORDED' ORDER BY occurred_at DESC LIMIT 500"
        ).fetchall()
        seen = set()
        for event in events:
            raw = event[0] if not isinstance(event, Mapping) else event.get("payload_json")
            payload = json.loads(raw or "{}")
            position_id = str(payload.get("position_id") or "")
            if position_id and position_id not in seen:
                seen.add(position_id)
                realized_net += _num(payload.get("realized_pnl_after_reported_trading_fees"))
    except Exception:
        # A missing legacy table is reported as unavailable, never represented as zero PnL.
        closed_count, realized_net = -1, 0.0

    market_lines = []
    for symbol in SYMBOLS:
        item = next((row for row in cycle.get("symbols", []) if row.get("symbol") == symbol), {})
        direction = str(item.get("signal") or "نامشخص")
        status = str(item.get("status") or "UNKNOWN")
        reason = str(item.get("entry_skipped_reason") or item.get("reason_fa") or item.get("reason") or "")
        market_lines.append(f"• {symbol}: {direction} | {status}" + (f" | {reason[:100]}" if reason else ""))

    gem_status, gem_summary = "نامشخص", "داده Gem Hunter در دسترس نیست"
    try:
        row = connection.execute(
            "SELECT payload_json FROM gem_hunter_scan_reports ORDER BY generated_at_utc DESC LIMIT 1"
        ).fetchone()
        if row:
            raw = row[0] if not isinstance(row, Mapping) else row.get("payload_json")
            gem = json.loads(raw or "{}")
            gem_status = str(gem.get("status") or "UNKNOWN")
            gem_summary = (
                f"فعال/کشف‌شده: {gem.get('discovered_candidate_count', 0)} | "
                f"Tier 1: {gem.get('gem_hunter_v3_tier1_count', 0)} | "
                f"Tier 2: {gem.get('gem_hunter_v3_tier2_count', 0)}"
            )
    except Exception:
        pass

    closed_text = "داده دفترکل در دسترس نیست" if closed_count < 0 else f"{closed_count}/50 | خالص ثبت‌شده پس از کارمزد: {realized_net:.4f} USDT"
    position_text = (
        f"{len(open_positions)} | PnL شناور: {floating:.4f} USDT"
        if positions_error is None else f"نامشخص ({positions_error})"
    )
    message = (
        f"📊 گزارش چهار‌ساعته CRYPTO SUPER RADAR\n"
        f"بازه UTC: {bucket}:00\n"
        f"پوزیشن‌های باز BloFin Demo: {position_text}\n"
        f"معاملات بسته‌شده از هدف ۵۰: {closed_text}\n"
        f"چرخه اخیر: {cycle.get('status')} | سفارش ارسال‌شده: {'بله' if cycle.get('orders_submitted') else 'خیر'}\n"
        f"بازارهای اصلی:\n" + "\n".join(market_lines) +
        f"\nGem Hunter ({gem_status}): {gem_summary}\n"
        f"توجه: PnL تحقق‌یافته گزارش‌شده، Funding را شامل نمی‌شود مگر آنکه جداگانه تطبیق شده باشد."
    )
    try:
        result = notifier.send_once(event_key, message)
        return str(result.get("status") or "UNKNOWN")
    except Exception as exc:
        detail = str(exc)[:180] if type(exc).__name__ == "TelegramNotificationError" else type(exc).__name__
        logging.getLogger(__name__).error(
            "FOUR_HOUR_TELEGRAM_SUMMARY_FAILED error_type=%s safe_detail=%s",
            type(exc).__name__, detail,
        )
        return "FAILED"

def preflight_errors(environ: Mapping[str, str] | None = None) -> list[str]:
    env = os.environ if environ is None else environ
    errors = []
    if not _enabled(env.get("CHALLENGE_1_V2_DEMO_AUTOPILOT_ENABLED")):
        errors.append("CHALLENGE_1_V2_DEMO_AUTOPILOT_ENABLED must be true")
    if not str(env.get("TURSO_DATABASE_URL", "")).strip():
        errors.append("missing TURSO_DATABASE_URL")
    if not str(env.get("TURSO_AUTH_TOKEN", "")).strip():
        errors.append("missing TURSO_AUTH_TOKEN")
    if _enabled(env.get("BLOFIN_DEMO_SMOKE_TEST_ENABLED")):
        errors.append("BLOFIN_DEMO_SMOKE_TEST_ENABLED must remain false")
    if _enabled(env.get("BLOFIN_DEMO_TRADING_ENABLED")):
        if str(env.get("BLOFIN_DEMO_AUTOPILOT_ENABLED", "")).strip().lower() != "false":
            errors.append("legacy BLOFIN_DEMO_AUTOPILOT_ENABLED must remain false")
        from .blofin_demo_readonly import DEMO_TRADE_CREDENTIAL_ENV
        missing = [
            field for field, aliases in DEMO_TRADE_CREDENTIAL_ENV.items()
            if not any(str(env.get(alias, "")).strip() for alias in aliases)
        ]
        if missing:
            errors.append("missing BloFin Demo trade credentials: " + ",".join(missing))
    return errors


def build_v2_demo_risk_policy():
    """Return the four-slot Demo policy with evenly allocated risk and margin."""
    from .blofin_demo_executor import BloFinDemoRiskPolicy
    return BloFinDemoRiskPolicy(
        risk_per_trade_pct=0.0025,
        daily_loss_limit_pct=0.01,
        max_drawdown_pct=0.05,
        max_margin_usage_pct=0.10,
        max_aggregate_risk_pct=0.005,
        max_position_notional_usdt=5000.0,
        max_leverage=1,
        max_concurrent_positions=4,
        min_reward_risk=1.8,
    )


def _safe_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Credential-free per-symbol audit allowlist; missing proof stays missing."""
    allowed = (
        "execution_profile", "signal", "status", "reason", "reason_fa", "analysis_reason_fa",
        "entry_price", "entry", "stop_loss", "take_profit", "regime", "market_data_proof",
        "contract_specs", "market_quote", "signal_id", "signal_candle_open_utc",
        "ai_review", "second_ai_review", "ai_reviews", "ai_consensus", "ai_status",
        "ai_review_reason", "ai_request_attempted", "ai_model", "ai_decision", "ai_reason_fa",
        "ai_response_validated", "ai_model_verified", "ai_error_type", "ai_error_code",
        "ai_http_status", "ai_skip_reason_code", "orders_submitted", "execution_result",
        "entry_skipped_reason", "mode", "exit_manager_summary", "demo_entry_context",
        "easy_demo_entry_mode", "entry_gate_policy", "elliott_rejection_reason",
        "trader_personality_profile", "trader_personality_active", "personality_execution_mode",
        "fear_greed", "market_psychology_evidence", "learning_experience_id", "learning_memory_status", "instrument_id", "opportunity_ranking",
        "elliott_evidence_snapshot", "challenge1_v2_evidence", "challenge1_evidence",
        "elliott_wave", "wave_evidence", "trend_evidence", "filter_evidence",
        "confirmation_filters", "confirmed_filters", "failed_filters", "opposing_factors",
        "risk_factors", "reasons_fa", "demo_learning_gate", "score_parts", "confidence_score", "confirmation_score",
        "risk_score", "gross_rr", "net_reward_risk", "atr", "atr_value", "funding_rate",
        "spread_fraction", "rejection_code", "block_reason_code", "data_quality",
        "trade_context", "market_data_diagnostics", "fast_trigger_diagnostic",
        "early_w3_diagnostic", "wave4_fibonacci", "rsi_divergence_guard", "funding",
        "funding_classification", "entry_skipped_reason_code", "filter_results", "gate_results",
    )
    return {key: record.get(key) for key in allowed if key in record}


def persist_result(connection: Any, *, cycle_id: str, symbol: str, result: Mapping[str, Any],
                   started_at: str, finished_at: str) -> None:
    safe = _safe_record(result)
    observation = evaluate_alpha_observation(
        result, cycle_id=cycle_id, observed_at_utc=finished_at, symbol=symbol,
    )
    observation["opportunity_ranking"] = result.get("opportunity_ranking") or {"status": "UNAVAILABLE"}
    safe["personality_observation"] = observation
    experience_id = str(result.get("learning_experience_id") or alpha_experience_id(cycle_id, symbol))
    safe["learning_experience_id"] = experience_id
    if result.get("learning_memory_status") == "DECISION_RECORDED":
        safe["learning_memory_status"] = "DECISION_RECORDED"
    else:
        try:
            record_alpha_decision(connection, cycle_id=cycle_id, symbol=symbol, result={**safe, "alpha_observation": observation})
            safe["learning_memory_status"] = "DECISION_RECORDED"
        except Exception as memory_exc:
            safe["learning_memory_status"] = "WRITE_FAILED"
            logging.getLogger(__name__).warning("ALPHA_LEARNING_DECISION_WRITE_FAILED error_type=%s", type(memory_exc).__name__)

    def write_symbol_record():
        connection.execute("""CREATE TABLE IF NOT EXISTS challenge1_v2_autopilot_cycles (
            cycle_id TEXT NOT NULL, symbol TEXT NOT NULL, started_at_utc TEXT NOT NULL,
            finished_at_utc TEXT NOT NULL, environment TEXT NOT NULL, mode TEXT NOT NULL,
            status TEXT NOT NULL, signal TEXT, reason TEXT, orders_submitted INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL, PRIMARY KEY (cycle_id, symbol))""")
        connection.execute("""CREATE TABLE IF NOT EXISTS trader_personality_observations (
            cycle_id TEXT NOT NULL, symbol TEXT NOT NULL, profile_id TEXT NOT NULL,
            observed_at_utc TEXT NOT NULL, profile_decision TEXT NOT NULL,
            missed_opportunity_candidate INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL,
            PRIMARY KEY (cycle_id, symbol, profile_id))""")
        connection.execute("""INSERT OR REPLACE INTO trader_personality_observations
            (cycle_id,symbol,profile_id,observed_at_utc,profile_decision,
             missed_opportunity_candidate,payload_json)
            VALUES (?,?,?,?,?,?,?)""",
            (cycle_id, str(observation.get("symbol") or symbol),
             str(observation.get("profile_id") or "ALPHA"),
             str(observation.get("observed_at_utc") or finished_at),
             str(observation.get("profile_decision") or "UNKNOWN"),
             int(bool(observation.get("missed_opportunity_candidate"))),
             json.dumps(observation,ensure_ascii=False,sort_keys=True,default=str)))
        connection.execute("""INSERT OR REPLACE INTO challenge1_v2_autopilot_cycles
            (cycle_id,symbol,started_at_utc,finished_at_utc,environment,mode,status,signal,reason,orders_submitted,payload_json)
            VALUES (?,?,?,?, 'BLOFIN_DEMO',?,?,?,?,?,?)""",
            (cycle_id,symbol,started_at,finished_at,str(result.get("mode") or "DRY_RUN"),
             str(safe.get("status") or "UNKNOWN"),str(safe.get("signal") or "UNKNOWN"),
             str(safe.get("reason") or ""),int(bool(result.get("orders_submitted"))),
             json.dumps(safe,ensure_ascii=False,sort_keys=True,default=str)))

    retry_transaction = getattr(connection, "run_transaction", None)
    if callable(retry_transaction):
        retry_transaction(write_symbol_record, retries=3)
    else:
        write_symbol_record()
        connection.commit()


def _rows(value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        value = value.get("data", value)
        if isinstance(value, Mapping):
            value = [value]
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def _exit_id(prefix: str, position_id: str) -> str:
    return (prefix + hashlib.sha256(position_id.encode()).hexdigest()[:20])[:32]


def _strict_exchange_rows(value: Any, label: str) -> list[Mapping[str, Any]]:
    """Accept only a complete list-shaped exchange response; malformed data fails closed."""
    if isinstance(value, Mapping) and "data" in value:
        value = value["data"]
    if not isinstance(value, list) or any(not isinstance(row, Mapping) for row in value):
        raise ValueError(f"{label.upper()}_RESPONSE_INVALID")
    return value


def manage_open_positions(client: Any, store: Any, *, now_ms: int | None = None, notifier: Any | None = None, connection: Any | None = None) -> dict[str, Any]:
    """Manage exact Turso-journaled V2 positions; ambiguous state never triggers a write."""
    now_ms = int(now_ms if now_ms is not None else datetime.now(timezone.utc).timestamp() * 1000)
    states = store.list_v2_position_exit_states(active_only=True, limit=100)
    results = []
    for wrapped in states:
        pid = ""
        try:
            state = dict(wrapped.get("payload") or wrapped)
            pid, inst = str(state.get("position_id") or ""), str(state.get("instrument_id") or "").upper()
            if not pid or not inst or state.get("status") in {"HALTED", "CLOSED"}:
                continue
            positions = _strict_exchange_rows(
                client.get_positions(inst_id=inst), "positions"
            )
            for position_row in positions:
                if not all(key in position_row for key in ("positionId", "instId", "positionSide", "positions")):
                    raise ValueError("POSITIONS_RESPONSE_MISSING_REQUIRED_FIELDS")
                position_size = Decimal(str(position_row["positions"]))
                if not position_size.is_finite():
                    raise ValueError("POSITIONS_RESPONSE_NONFINITE_SIZE")
            open_symbol_positions = [
                p for p in positions
                if str(p.get("instId") or "").upper() == inst
                and Decimal(str(p["positions"])) != 0
            ]
            exact = [p for p in open_symbol_positions
                if str(p.get("positionId") or "") == pid
                and str(p.get("positionSide") or "").lower() == "net"]
            if len(exact) != 1:
                if not exact and open_symbol_positions:
                    results.append({"position_id":pid,"status":"OTHER_OPEN_POSITION_REMAINS",
                        "open_positions":len(open_symbol_positions)})
                    continue
                # A missing live position is not proof of closure. Reconcile exact
                # positionId against Demo partial/closed history before recording.
                if not exact:
                    try:
                        # Require complete, read-only exchange snapshots for both regular
                        # orders and exchange-managed TP/SL orders before releasing exposure.
                        open_orders = _strict_exchange_rows(
                            client.get_open_orders(inst_id=inst), "open_orders"
                        )
                        open_tpsl = _strict_exchange_rows(
                            client.get_open_tpsl_orders(inst_id=inst, limit=100), "open_tpsl_orders"
                        )
                        if open_orders or open_tpsl:
                            results.append({"position_id":pid,"status":"EXCHANGE_CLOSED_BUT_ORDERS_REMAIN",
                                "open_orders":len(open_orders),"open_tpsl_orders":len(open_tpsl)})
                            continue
                        partial_rows = _strict_exchange_rows(
                            client.get_positions_history(inst_id=inst, state="partially_closed", limit=100),
                            "partial_position_history",
                        )
                        closed_rows = _strict_exchange_rows(
                            client.get_positions_history(inst_id=inst, state="closed", limit=100),
                            "closed_position_history",
                        )
                        lot_size = None
                        try:
                            contract = client.get_tradable_instrument(inst)
                            if isinstance(contract, Mapping):
                                lot_size = contract.get("lotSize")
                        except Exception:
                            # The 0.5% fallback remains available if contract metadata
                            # cannot be refreshed; never guess a lot step.
                            lot_size = None
                        outcome = store.record_closed_position_outcome(
                            instrument_id=inst, history_rows=closed_rows, partial_rows=partial_rows,
                            client_order_id=str(state.get("client_order_id") or ""), position_id=pid,
                            position_confirmed_closed=True, no_open_orders_confirmed=True,
                            lot_size=lot_size,
                        )
                        if isinstance(outcome, Mapping) and outcome.get("status") == "RECORDED":
                            history = [r for r in (partial_rows + closed_rows)
                                if str(r.get("positionId") or "") == pid]
                            raw_reason = " ".join(str(
                                next((r.get(k) for r in reversed(history) if r.get(k)),
                                     state.get("exit_reason") or "")
                            ) for k in ("closeType", "closeReason", "reason", "exitType")).strip().upper()
                            if str(state.get("status") or "").upper() == "TIME_EXIT_PENDING" or str(state.get("exit_order_id") or "").startswith("TIME"):
                                exit_reason = "TIME_EXIT"
                            elif any(term in raw_reason for term in ("STOP", "SL", "LOSS")):
                                exit_reason = "SL"
                            elif any(term in raw_reason for term in ("TAKE", "TP", "PROFIT")):
                                exit_reason = "TP"
                            else:
                                exit_reason = raw_reason[:48] or "EXCHANGE_CLOSED"
                            state.update(status="CLOSED", exit_reason=exit_reason,
                                closed_history_ids=outcome.get("history_ids", []))
                            if connection is not None and state.get("learning_experience_id"):
                                try:
                                    state["learning_outcome"] = record_alpha_outcome(
                                        connection, state=state, outcome=outcome, exit_reason=exit_reason,
                                    )
                                except Exception as memory_exc:
                                    state["learning_outcome"] = {"status": "WRITE_FAILED", "error_type": type(memory_exc).__name__}
                                    logging.getLogger(__name__).warning("ALPHA_LEARNING_OUTCOME_WRITE_FAILED error_type=%s", type(memory_exc).__name__)
                            store.save_v2_position_exit_state(state)
                            if notifier is not None:
                                notifier.notify_async(
                                    f"challenge1-v2:closed:{pid}",
                                    f"🏁 معامله {inst} پایان یافت\nجهت: {state.get('side')}\nدلیل خروج: {exit_reason}\n"
                                    f"PnL خالص (شامل کارمزد و Funding): {outcome.get('net_pnl')} USDT",
                                )
                            results.append({"position_id":pid,"status":"CLOSED_RECONCILED","exit_reason":exit_reason})
                            continue
                        outcome_status = str((outcome or {}).get("status") or "CLOSE_HISTORY_NOT_RECONCILED")
                        if outcome_status == "EXCHANGE_CLOSED_PENDING_OUTCOME":
                            state.update(status="EXCHANGE_CLOSED_PENDING_OUTCOME",
                                exit_reason="EXCHANGE_CLOSED",
                                outcome_reconciliation_pending=True)
                            store.save_v2_position_exit_state(state)
                            results.append({"position_id":pid,"status":outcome_status,
                                "exposure_released":True,"outcome_recorded":False})
                            continue
                        if outcome_status == "RECONCILE_STUCK" and notifier is not None:
                            try:
                                recipient = notifier.resolve_recipient()
                                notifier.notify_async(
                                    f"challenge1-v2:reconcile-stuck:{pid}",
                                    f"⚠️ هشدار تطبیق BloFin: پوزیشن {inst} با شناسه {pid} پس از ۶ چرخه تطبیق نشد. "
                                    f"وضعیت RECONCILE_STUCK ثبت شد؛ اسلات ظرفیت تا رفع مغایرت رزرو می‌ماند. "
                                    f"گیرنده تلگرام: @{recipient['username']}",
                                )
                            except Exception as notify_exc:
                                logging.getLogger(__name__).warning(
                                    "RECONCILE_STUCK_TELEGRAM_FAILED position_id=%s error_type=%s",
                                    pid, type(notify_exc).__name__,
                                )
                        results.append({"position_id":pid,"status":outcome_status,
                            "reconcile_attempts":(outcome or {}).get("reconcile_attempts")})
                        continue
                    except Exception as exc:
                        results.append({"position_id":pid,"status":"CLOSE_HISTORY_CHECK_FAILED","error_type":type(exc).__name__})
                        continue
                results.append({"position_id":pid,"status":"POSITION_NOT_EXACTLY_IDENTIFIED"})
                continue
            marks = _rows(client.get_mark_price(inst_id=inst))
            if len(marks) != 1 or not marks[0].get("markPrice"):
                results.append({"position_id":pid,"status":"MARK_PRICE_UNAVAILABLE"})
                continue
            mark, entry, stop = Decimal(str(marks[0]["markPrice"])), Decimal(str(state["entry_price"])), Decimal(str(state["initial_stop_loss"]))
            risk, side = abs(entry-stop), str(state["side"]).upper()
            if risk <= 0 or side not in {"LONG","SHORT"}:
                results.append({"position_id":pid,"status":"INVALID_RISK_STATE"})
                continue
            target = entry + risk*Decimal("1.2") if side=="LONG" else entry-risk*Decimal("1.2")
            reached = mark >= target if side=="LONG" else mark <= target
            if reached and not state.get("tp1_executed",False) and state.get("status") not in {"TIME_EXIT_PENDING","TIME_EXIT_MARKET_PENDING"}:
                cid = _exit_id("TP1",pid)
                if state.get("status") != "TP1_PENDING":
                    # Persist intent before the exchange write. A restart never blindly resubmits.
                    state.update(status="TP1_PENDING",tp1_exit_order_id=cid)
                    store.save_v2_position_exit_state(state)
                    client.partial_close_reduce_only(inst_id=inst,client_order_id=cid,position_id=pid)
                details = _rows(client.get_order_detail(inst,client_order_id=cid))
                detail = next((d for d in details if str(d.get("clientOrderId") or "")==cid),None)
                half = Decimal(str(state["original_size"]))/Decimal("2")
                if not detail or str(detail.get("state") or "").lower() not in {"filled","partially_filled"} or Decimal(str(detail.get("filledSize") or "0")) != half:
                    results.append({"position_id":pid,"status":"TP1_FILL_UNCONFIRMED"})
                    continue
                net_be, tpsl = state.get("net_break_even_price"), str(state.get("sl_tpsl_id") or "")
                if not net_be or not tpsl:
                    results.append({"position_id":pid,"status":"NET_BE_OR_TPSL_ID_MISSING"})
                    continue
                amended = client.amend_or_replace_sl(inst_id=inst,tpsl_id=tpsl,new_stop_loss=str(net_be),
                    request_id=_exit_id("BE",pid),position_id=pid)
                if amended.get("sl_verified") is not True:
                    results.append({"position_id":pid,"status":"SL_AMENDMENT_UNVERIFIED"})
                    continue
                state.update(tp1_executed=True,remaining_size=str(Decimal(str(state["original_size"]))-half),
                    status="TP1_EXECUTED",break_even_stop_loss=str(net_be),tp1_exit_order_id=cid)
                store.save_v2_position_exit_state(state)
                if notifier is not None:
                    notifier.notify_async(
                        f"challenge1-v2:tp1:{pid}",
                        f"🎯 TP1 تأیید شد: {inst}\nجهت: {side}\nپرشدن: ۵۰٪ حجم\n"
                        f"حد ضرر به نقطه سربه‌سر منتقل و تأیید شد: {net_be}",
                    )
                results.append({"position_id":pid,"status":"TP1_EXECUTED_SL_VERIFIED"})
                continue
            candles = client.get_candles(inst,bar="15m",limit=30)
            entry_ms, closed = int(state.get("entry_time_ms") or 0), set()
            for candle in candles if isinstance(candles,list) else []:
                try:
                    ts=int(candle[0])
                    if str(candle[8])=="1" and ts>=entry_ms and ts+900000<=now_ms:
                        closed.add(ts)
                except (IndexError,TypeError,ValueError):
                    continue
            state["candles_elapsed"]=max(int(state.get("candles_elapsed") or 0),len(closed))
            # Quantitative PositionManager is wired into the live Demo monitor;
            # existing exchange order identity/verification remains authoritative.
            if candles and len(candles) >= 16:
                try:
                    rows = [x for x in candles if isinstance(x, (list, tuple)) and len(x) >= 6 and str(x[8] if len(x)>8 else "1")=="1"]
                    closes = [float(x[4]) for x in rows]
                    highs = [float(x[2]) for x in rows]
                    lows = [float(x[3]) for x in rows]
                    if len(closes) >= 15:
                        deltas = [closes[i]-closes[i-1] for i in range(1,len(closes))]
                        gains = sum(max(v,0) for v in deltas[-14:])/14
                        losses = sum(max(-v,0) for v in deltas[-14:])/14
                        rsi_now = 100.0 if losses==0 else 100-(100/(1+gains/losses))
                        prev_deltas = deltas[:-1][-14:]
                        pg = sum(max(v,0) for v in prev_deltas)/14 if prev_deltas else 0
                        pl = sum(max(-v,0) for v in prev_deltas)/14 if prev_deltas else 0
                        rsi_prev = 100.0 if pl==0 else 100-(100/(1+pg/pl))
                        tr = [max(highs[i]-lows[i],abs(highs[i]-closes[i-1]),abs(lows[i]-closes[i-1])) for i in range(1,len(closes))]
                        atr14 = sum(tr[-14:])/14
                        pm_action = PositionManager().on_tick({"side":side,"entry_price":float(entry),"initial_stop_loss":float(state["initial_stop_loss"]),"stop_loss":float(stop),"entry_time":datetime.fromtimestamp(int(state.get("entry_time_ms") or now_ms)/1000,timezone.utc).isoformat()}, {"close":float(closes[-1])}, {"rsi14":rsi_now,"previous_rsi14":rsi_prev,"atr14":atr14,"last_confirmed_swing_low":min(lows[-7:-2]) if len(lows)>=7 else None,"last_confirmed_swing_high":max(highs[-7:-2]) if len(highs)>=7 else None,"now":datetime.fromtimestamp(now_ms/1000,timezone.utc).isoformat()})
                        if pm_action.action == ActionType.CLOSE and int(state.get("candles_elapsed") or 0) < 12:
                            from .ai_supervisor import run_groq_position_exit_review
                            groq_exit = run_groq_position_exit_review(
                                state, market_context={"mark_price": str(mark), "rsi14": rsi_now,
                                    "previous_rsi14": rsi_prev, "atr14": atr14,
                                    "reason": pm_action.reason, "candles_elapsed": state.get("candles_elapsed")},
                            )
                            state["last_groq_exit_review"] = groq_exit
                            if groq_exit.get("approved") is not True:
                                store.save_v2_position_exit_state(state)
                                results.append({"position_id":pid,"status":"GROQ_EXIT_BLOCKED",
                                    "decision":groq_exit.get("decision"),"reason":groq_exit.get("reason"),
                                    "error_type":groq_exit.get("error_type")})
                                continue
                            cid=_exit_id("PMX",pid); state.update(status="POSITION_MANAGER_CLOSE_PENDING",exit_order_id=cid,exit_reason=pm_action.reason); store.save_v2_position_exit_state(state)
                            receipt=client.place_market_exit_reduce_only(inst_id=inst,client_order_id=cid,position_id=pid); state["position_manager_close_receipt"]=receipt; store.save_v2_position_exit_state(state)
                            results.append({"position_id":pid,"status":"POSITION_MANAGER_CLOSE_SUBMITTED","reason":pm_action.reason}); continue
                        if pm_action.action == ActionType.MOVE_STOP and pm_action.stop_loss is not None:
                            tpsl=str(state.get("sl_tpsl_id") or "")
                            if tpsl:
                                amended=client.amend_or_replace_sl(inst_id=inst,tpsl_id=tpsl,new_stop_loss=str(pm_action.stop_loss),request_id=_exit_id("PMS",pid),position_id=pid)
                                if amended.get("sl_verified") is True:
                                    state.update(stop_loss=pm_action.stop_loss,position_manager_last_action=pm_action.reason); store.save_v2_position_exit_state(state)
                except Exception as pm_exc:
                    state["position_manager_error_type"]=type(pm_exc).__name__

            current_status=str(state.get("status") or "").upper()
            if current_status=="TIME_EXIT_MARKET_PENDING":
                market_cid=_exit_id("TMKT",pid)
                market_details=_rows(client.get_order_detail(inst,client_order_id=market_cid))
                existing=next((d for d in market_details if str(d.get("clientOrderId") or "")==market_cid),None)
                results.append({"position_id":pid,"status":"TIME_EXIT_MARKET_PENDING" if existing else "TIME_EXIT_MARKET_UNRESOLVED"})
                continue
            if current_status=="TIME_EXIT_PENDING":
                pending_cycles=int(state.get("time_exit_pending_cycles") or 0)+1
                pending_candles=max(0,state["candles_elapsed"]-int(state.get("time_exit_started_candles") or state["candles_elapsed"]))
                state.update(time_exit_pending_cycles=pending_cycles,time_exit_pending_candles=pending_candles)
                store.save_v2_position_exit_state(state)
                if pending_candles>=1 or pending_cycles>=2:
                    old_cid=str(state.get("exit_order_id") or "")
                    receipt=state.get("time_exit_receipt") or {}
                    receipt_data=receipt.get("data") if isinstance(receipt,Mapping) else None
                    receipt_row=receipt_data[0] if isinstance(receipt_data,list) and receipt_data and isinstance(receipt_data[0],Mapping) else {}
                    old_order_id=str(receipt_row.get("orderId") or "") or None
                    canceled=client.cancel_order(inst_id=inst,client_order_id=old_cid,order_id=old_order_id)
                    if str(canceled.get("status") or "")=="ALREADY_FILLED":
                        results.append({"position_id":pid,"status":"TIME_EXIT_LIMIT_ALREADY_FILLED"})
                        continue
                    market_cid=_exit_id("TMKT",pid)
                    state.update(status="TIME_EXIT_MARKET_PENDING",time_exit_market_order_id=market_cid,
                        time_exit_cancel_receipt=canceled)
                    store.save_v2_position_exit_state(state)
                    market_receipt=client.place_market_exit_reduce_only(
                        inst_id=inst,client_order_id=market_cid,position_id=pid)
                    state.update(time_exit_market_receipt=market_receipt)
                    store.save_v2_position_exit_state(state)
                    results.append({"position_id":pid,"status":"TIME_EXIT_MARKET_SUBMITTED"})
                else:
                    results.append({"position_id":pid,"status":"TIME_EXIT_ALREADY_PENDING",
                        "pending_cycles":pending_cycles,"pending_candles":pending_candles})
                continue
            if state["candles_elapsed"]>=12:
                cid=_exit_id("TIME",pid)
                state.update(status="TIME_EXIT_PENDING",exit_order_id=cid,
                    time_exit_pending_cycles=0,time_exit_pending_candles=0,
                    time_exit_started_candles=state["candles_elapsed"])
                store.save_v2_position_exit_state(state)
                instrument=client.get_tradable_instrument(inst)
                tick=Decimal(str(instrument["tickSize"]))
                close_side="sell" if side=="LONG" else "buy"
                rounding=ROUND_FLOOR if close_side=="sell" else ROUND_CEILING
                limit_price=(mark/tick).to_integral_value(rounding=rounding)*tick
                receipt=client.place_limit_exit_reduce_only(inst_id=inst,limit_price=format(limit_price,"f"),
                    client_order_id=cid,position_id=pid)
                state.update(time_exit_receipt=receipt)
                store.save_v2_position_exit_state(state)
                results.append({"position_id":pid,"status":"TIME_EXIT_SUBMITTED","limit_price":format(limit_price,"f")})
            else:
                store.save_v2_position_exit_state(state)
                results.append({"position_id":pid,"status":"MONITORED","candles_elapsed":state["candles_elapsed"]})
        except Exception as exc:
            results.append({"position_id":pid or "UNKNOWN","status":"EXIT_MANAGEMENT_ERROR","error_type":type(exc).__name__})
    return {"positions_checked":len(states),"results":results}


def _persist_entry_state(client: Any, store: Any, execution: Mapping[str, Any],
                         signal: Mapping[str, Any], *, now_ms: int) -> dict[str, Any]:
    pid=str(execution.get("position_id") or "")
    cid=str(execution.get("client_order_id") or "")
    inst=str(execution.get("instrument_id") or signal.get("instrument_id") or "").upper()
    if not pid or not cid or not inst:
        raise RuntimeError("Entry fill lacks exact position/order identity.")
    tpsl=_rows(client.get_open_tpsl_orders(inst_id=inst,limit=100))
    side=str(execution.get("side") or signal.get("signal") or "").upper()
    close_side="sell" if side=="LONG" else "buy"
    qty=str(execution.get("filled_size") or execution.get("quantity_contracts") or "")
    stop=str(execution.get("stop_loss") or "")
    active=[]
    for row in tpsl:
        if str(row.get("instId") or "").upper()!=inst:
            continue
        if str(row.get("positionSide") or "").lower()!="net":
            continue
        if str(row.get("marginMode") or "").lower()!="isolated":
            continue
        if str(row.get("side") or "").lower()!=close_side:
            continue
        if str(row.get("state") or "").lower()!="live":
            continue
        if str(row.get("slTriggerPriceType") or "").lower()!="mark":
            continue
        if row.get("slTriggerPrice") in (None,""):
            continue
        try:
            if Decimal(str(row.get("slTriggerPrice"))) != Decimal(stop):
                continue
            sizes=[v for v in (row.get("size"),row.get("actualSize")) if v not in (None,"")]
            if not sizes or any(Decimal(str(v)) != Decimal(qty) for v in sizes):
                continue
        except Exception:
            continue
        active.append(row)
    if len(active)!=1:
        raise RuntimeError("Exact full-size active protective SL could not be linked by supported exchange fields.")
    state={"position_id":pid,"client_order_id":cid,"instrument_id":inst,
        "learning_experience_id": str(signal.get("learning_experience_id") or ""),
        "side":side,
        "entry_price":str(execution.get("entry_price") or execution.get("entry_reference_price") or ""),
        "initial_stop_loss":stop,
        "original_size":qty,"remaining_size":qty,"tp1_executed":False,"candles_elapsed":0,
        "entry_time_ms":now_ms,"sl_tpsl_id":str(active[0].get("tpslId") or ""),
        "net_break_even_price":execution.get("net_break_even_price"),"status":"OPEN"}
    if not all(state[k] for k in ("side","entry_price","initial_stop_loss","original_size","sl_tpsl_id","net_break_even_price")):
        raise RuntimeError("Entry result lacks fee-adjusted net break-even or protective-order evidence.")
    return store.save_v2_position_exit_state(state)


def _blofin_api_error_kind(exc: BaseException) -> str | None:
    """Return a category only for transient BloFin transport/HTTP failures."""
    response = getattr(exc, "response", None)
    raw_status = (
        getattr(exc, "status_code", None)
        or getattr(exc, "http_status", None)
        or getattr(response, "status_code", None)
    )
    try:
        status = int(raw_status) if raw_status is not None else None
    except (TypeError, ValueError):
        status = None
    if status == 429:
        return "HTTP_429"
    if status is not None and 500 <= status <= 599:
        return f"HTTP_{status}"
    name = type(exc).__name__.casefold()
    if "timeout" in name or "timedout" in name:
        return "TIMEOUT"
    if any(token in name for token in ("connectionerror", "connectionreset", "connectionaborted", "connecterror")):
        return "NETWORK_CONNECTION"
    return None


def _api_error_streak(connection: Any) -> int:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS challenge1_v2_api_safety_state (
            state_id INTEGER PRIMARY KEY CHECK(state_id=1),
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_failure_kind TEXT,
            updated_at_utc TEXT NOT NULL
        )"""
    )
    row = connection.execute(
        "SELECT consecutive_failures FROM challenge1_v2_api_safety_state WHERE state_id=1"
    ).fetchone()
    return int(row[0] or 0) if row else 0


def _save_api_error_streak(connection: Any, count: int, failure_kind: str | None) -> None:
    connection.execute(
        """INSERT INTO challenge1_v2_api_safety_state
           (state_id, consecutive_failures, last_failure_kind, updated_at_utc)
           VALUES (1, ?, ?, ?)
           ON CONFLICT(state_id) DO UPDATE SET
             consecutive_failures=excluded.consecutive_failures,
             last_failure_kind=excluded.last_failure_kind,
             updated_at_utc=excluded.updated_at_utc""",
        (max(0, int(count)), failure_kind, _utc_now()),
    )
    connection.commit()


def _demo_learning_context(client: Any, connection: Any, direction: str) -> dict[str, Any]:
    """Real same-direction/daily evidence; missing evidence blocks entry."""
    same_direction = 99
    try:
        rows = _summary_rows(client.get_positions())
        same_direction = 0
        for row in rows:
            size = Decimal(str(row.get("positions") or 0))
            if size == 0:
                continue
            side = "LONG" if size > 0 else "SHORT"
            if side == direction:
                same_direction += 1
    except Exception:
        same_direction = 99
    trades_today = 99
    minutes_since_last = None
    daily_loss_pct = 99.0
    try:
        today = datetime.now(timezone.utc).date().isoformat()
        row = connection.execute(
            "SELECT COUNT(*), MAX(finished_at_utc) FROM challenge1_v2_autopilot_cycles "
            "WHERE orders_submitted=1 AND substr(finished_at_utc,1,10)=?", (today,)).fetchone()
        trades_today = int(row[0] or 0)
        if row[1]:
            last = datetime.fromisoformat(str(row[1]).replace("Z", "+00:00"))
            minutes_since_last = (datetime.now(timezone.utc) - last).total_seconds() / 60.0
        snap = connection.execute(
            "SELECT equity_usdt FROM blofin_demo_equity_snapshots WHERE utc_day=? "
            "ORDER BY sampled_at ASC, sequence ASC LIMIT 1", (today,)).fetchone()
        latest = connection.execute(
            "SELECT equity_usdt FROM blofin_demo_equity_snapshots WHERE utc_day=? "
            "ORDER BY sampled_at DESC, sequence DESC LIMIT 1", (today,)).fetchone()
        if snap and latest and float(snap[0]) > 0:
            daily_loss_pct = max(0.0, (float(snap[0]) - float(latest[0])) / float(snap[0]) * 100.0)
        elif trades_today == 0:
            daily_loss_pct = 0.0
    except Exception:
        pass
    return {"same_direction_positions": same_direction, "trades_today": trades_today,
            "minutes_since_last_entry": minutes_since_last, "daily_loss_pct": daily_loss_pct}


def rank_alpha_symbol_order(
    symbols: tuple[str, ...],
    analyses: Mapping[str, Mapping[str, Any]],
    *,
    learning_context_by_symbol: Mapping[str, str] | None = None,
) -> tuple[tuple[str, ...], dict[str, dict[str, Any]]]:
    """Return stable descending ALPHA priority; unavailable scores always sort last."""
    contexts = learning_context_by_symbol or {}
    ranks: dict[str, dict[str, Any]] = {}
    original_index = {symbol: index for index, symbol in enumerate(symbols)}
    for symbol in symbols:
        result = analyses.get(symbol)
        if not isinstance(result, Mapping) or str(result.get("signal") or "").upper() not in {"LONG", "SHORT"}:
            ranks[symbol] = {"status": "UNAVAILABLE", "rank_score": None, "reason": "NO_DIRECTIONAL_CANDIDATE"}
            continue
        ranks[symbol] = rank_alpha_opportunity(
            result, learning_context=str(contexts.get(symbol) or ""),
        )
    ordered = tuple(sorted(
        symbols,
        key=lambda symbol: (
            ranks[symbol].get("rank_score") is None,
            -(float(ranks[symbol]["rank_score"]) if ranks[symbol].get("rank_score") is not None else 0.0),
            original_index[symbol],
        ),
    ))
    return ordered, ranks


def run_cycle(client: Any, connection: Any, *, analyzer=None, symbols: tuple[str,...]=SYMBOLS,
              executor: Any | None=None, environ: Mapping[str,str] | None=None,
              notifier: Any | None=None) -> dict[str,Any]:
    default_analyzer = analyzer is None
    if analyzer is None:
        from .challenge1_v2_orchestration import analyze_challenge1_v2_market, apply_challenge1_v2_groq_review
        analyzer=analyze_challenge1_v2_market
    else:
        apply_challenge1_v2_groq_review = None
    env=os.environ if environ is None else environ
    trading_active=_enabled(env.get("CHALLENGE_1_V2_DEMO_AUTOPILOT_ENABLED")) and _enabled(env.get("BLOFIN_DEMO_TRADING_ENABLED"))
    requested_personality = str(env.get("CHALLENGE_1_V2_TRADER_PERSONALITY") or "ALPHA").strip().upper()
    alpha_profile_active = (
        requested_personality == "ALPHA"
        and trading_active
        and _enabled(env.get("CHALLENGE_1_V2_EASY_DEMO_ENTRY_MODE"))
        and not _enabled(env.get("BLOFIN_LIVE_ENABLED"))
    )
    easy_demo_entry_mode = (
        trading_active
        and _enabled(env.get("CHALLENGE_1_V2_EASY_DEMO_ENTRY_MODE"))
        and not _enabled(env.get("BLOFIN_LIVE_ENABLED"))
    )
    if trading_active and executor is None:
        raise RuntimeError("Demo trading flags enabled without BloFinDemoExecutor.")
    cycle_id,started_at=uuid.uuid4().hex,_utc_now()
    if notifier is None and str(env.get("TELEGRAM_BOT_TOKEN") or env.get("CSR_TELEGRAM_BOT_TOKEN") or "").strip():
        try:
            from .telegram_notifier import TelegramNotifier
            from .database import connect_database
            notifier = TelegramNotifier(
                token=str(env.get("TELEGRAM_BOT_TOKEN") or env.get("CSR_TELEGRAM_BOT_TOKEN") or ""),
                chat_id=env.get("TELEGRAM_CHAT_ID") or env.get("CSR_TELEGRAM_CHAT_ID") or None,
                connection_factory=connect_database,
            )
            try:
                recipient = notifier.resolve_recipient()
                logging.getLogger(__name__).info(
                    "TELEGRAM_RECIPIENT_LOCK_READY username=@%s chat_id=%s",
                    recipient["username"], recipient["chat_id"],
                )
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "TELEGRAM_RECIPIENT_LOCK_PENDING error_type=%s",
                    type(exc).__name__,
                )
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "TELEGRAM_NOTIFIER_INIT_FAILED error_type=%s",
                type(exc).__name__,
            )
            notifier = None
    # Existing positions are managed before the entry circuit breaker is consulted.
    exit_summary=manage_open_positions(client,executor.store,notifier=notifier,connection=connection) if trading_active else {"positions_checked":0,"results":[]}
    # End any Turso read/write transaction before the long market-data scan.
    connection.commit()
    rows=[]
    api_error_count = _api_error_streak(connection)
    safe_mode_active = False
    last_api_error_kind = None
    manage_only=_enabled(env.get("CHALLENGE_1_V2_MANAGE_ONLY"))

    # Phase A: collect technical evidence for every symbol without invoking Groq.
    # This allows a true portfolio-wide ALPHA ranking before the first reviewer call.
    analysis_cache: dict[str, Any] = {}
    deferred_groq_symbols: set[str] = set()
    scan_error_streak = api_error_count
    if not manage_only:
        for scan_symbol in symbols:
            if scan_error_streak >= 3:
                break
            try:
                if default_analyzer:
                    scanned = analyzer(client, scan_symbol, defer_groq_review=True)
                    deferred_groq_symbols.add(scan_symbol)
                else:
                    scanned = analyzer(client, scan_symbol)
                if not isinstance(scanned, Mapping):
                    raise TypeError("V2 analyzer returned a non-mapping result")
                analysis_cache[scan_symbol] = dict(scanned)
                scan_error_streak = 0
            except Exception as scan_exc:
                analysis_cache[scan_symbol] = scan_exc
                if _blofin_api_error_kind(scan_exc):
                    scan_error_streak += 1
                else:
                    scan_error_streak = 0
    else:
        for scan_symbol in symbols:
            analysis_cache[scan_symbol] = {
                "execution_profile":"CHALLENGE_1_V2","signal":"NO_TRADE",
                "status":"MANAGEMENT_ONLY","reason":"New entries disabled; existing V2 positions remain under exit management",
            }

    learning_contexts = {
        scan_symbol: (
            alpha_learning_context(connection, scan_symbol)
            if connection is not None and not isinstance(analysis_cache.get(scan_symbol), Exception)
            else "LEARNING_HISTORY_UNAVAILABLE"
        )
        for scan_symbol in symbols
    }
    ranked_symbols, alpha_ranks = rank_alpha_symbol_order(
        symbols,
        {key: value for key, value in analysis_cache.items() if isinstance(value, Mapping)},
        learning_context_by_symbol=learning_contexts,
    )
    ordered_symbols = ranked_symbols
    # alpha_learning_context performs remote Turso reads; do not carry that
    # interactive transaction into the per-symbol Groq/network review phase.
    connection.commit()

    for symbol in ordered_symbols:
        if safe_mode_active:
            safe = {"execution_profile":"CHALLENGE_1_V2","signal":"NO_TRADE",
                "status":"SAFE_MODE_API_ERROR",
                "reason":"Three consecutive BloFin API failures; new entries paused for this cycle",
                "api_error_count":api_error_count,"api_error_kind":last_api_error_kind,
                "orders_submitted":False,"mode":"SAFE_MODE",
                "exit_manager_summary":exit_summary.get("results", [])}
            finished_at=_utc_now()
            persist_result(connection,cycle_id=cycle_id,symbol=symbol,result=safe,
                started_at=started_at,finished_at=finished_at)
            rows.append({"symbol":symbol,**safe})
            continue
        api_error_kind = None
        try:
            cached_analysis = analysis_cache.get(symbol)
            if isinstance(cached_analysis, Exception):
                raise cached_analysis
            result = dict(cached_analysis or {})
            if not isinstance(result, Mapping):
                raise TypeError("V2 analyzer returned a non-mapping result")
            result["opportunity_ranking"] = alpha_ranks.get(symbol, {"status": "UNAVAILABLE", "rank_score": None})
            if symbol in deferred_groq_symbols and apply_challenge1_v2_groq_review is not None:
                # Groq can take minutes. Keep no interactive Turso transaction
                # open while waiting on the external reviewer.
                connection.commit()
                result = apply_challenge1_v2_groq_review(result)
            # A successful analyzer response means the preceding API failure streak is broken.
            api_error_count = 0
            last_api_error_kind = None
            _save_api_error_streak(connection, 0, None)
            safe=_safe_record(result)
            safe.update(execution_profile="CHALLENGE_1_V2",orders_submitted=False,
                mode="MANAGEMENT_ONLY" if manage_only else ("DEMO_AUTOPILOT" if trading_active else "DRY_RUN"),
                exit_manager_summary=exit_summary.get("results", []),
                trader_personality_profile=requested_personality,
                trader_personality_active=bool(alpha_profile_active),
                personality_execution_mode=(
                    "ALPHA_EASY_ENTRY_GROQ_STRICT_EXIT"
                    if alpha_profile_active else "SHADOW_OR_BASELINE"
                ))
            if easy_demo_entry_mode:
                safe.update(
                    easy_demo_entry_mode=True,
                    entry_gate_policy="ALPHA_GROQ_REQUIRED_STRICT_EXIT",
                )
            consensus=safe.get("ai_consensus")
            groq_review_rows = consensus.get("reviews") if isinstance(consensus, Mapping) else None
            raw_groq_status = str(
                (safe.get("ai_review") or {}).get("status")
                if isinstance(safe.get("ai_review"), Mapping)
                else consensus.get("reviewer_status") if isinstance(consensus, Mapping) else ""
            ).strip().upper()
            explicit_groq_veto = raw_groq_status in {"VETO", "REJECT", "REJECTED"}
            standard_approved = (
                isinstance(consensus, Mapping)
                and consensus.get("status") == "APPROVED_BY_GROQ"
                and consensus.get("single_reviewer_approval") is True
                and consensus.get("reviewer_id") == "groq"
                and not explicit_groq_veto
            )
            # Demo advisory approvals and vetoes are never accepted by the ALPHA execution gate.
            approved = standard_approved
            alpha_observation = evaluate_alpha_observation(safe, cycle_id=cycle_id, observed_at_utc=_utc_now(), symbol=symbol)
            alpha_rank = alpha_ranks.get(symbol, {"status": "UNAVAILABLE", "rank_score": None})
            alpha_observation["opportunity_ranking"] = alpha_rank
            alpha_observation["learning_context_status"] = ("VERIFIED_HISTORY_USED" if alpha_rank.get("verified_history_samples", 0) >= 5 else "INSUFFICIENT_VERIFIED_HISTORY")
            safe["opportunity_ranking"] = alpha_rank
            safe["alpha_observation"] = alpha_observation
            experience_id = alpha_experience_id(cycle_id, symbol)
            safe["learning_experience_id"] = experience_id
            try:
                record_alpha_decision(connection, cycle_id=cycle_id, symbol=symbol, result=safe)
                safe["learning_memory_status"] = "DECISION_RECORDED"
                # Persist the learning decision before any exchange order call;
                # do not leave Turso's interactive transaction idle over HTTP.
                connection.commit()
            except Exception as memory_exc:
                safe["learning_memory_status"] = "WRITE_FAILED"
                logging.getLogger(__name__).warning("ALPHA_LEARNING_DECISION_WRITE_FAILED error_type=%s", type(memory_exc).__name__)
            alpha_candidate = alpha_observation.get("profile_decision") == "ALPHA_ENTRY_CANDIDATE"
            demo_gate = {"approved": False, "status": "NOT_EVALUATED"}
            if trading_active and str(safe.get("signal") or "").upper() in {"LONG","SHORT"}:
                gate_context = _demo_learning_context(client, connection, str(safe.get("signal")).upper())
                demo_gate = evaluate_executor_gate(
                    result, leverage=int(env.get("CHALLENGE_1_V2_LEVERAGE","1")),
                    risk_pct=0.25, now_ms=int(datetime.now(timezone.utc).timestamp()*1000),
                    **gate_context)
                safe["demo_learning_gate"] = demo_gate
            if (trading_active and approved and demo_gate.get("approved") is True and str(safe.get("signal") or "").upper() in {"LONG","SHORT"}
                    and (not requested_personality == "ALPHA" or alpha_profile_active)
                    and (not alpha_profile_active or alpha_candidate)
                    and (not alpha_profile_active or safe.get("learning_memory_status") == "DECISION_RECORDED")):
                inst=str(result.get("instrument_id") or result.get("inst_id") or symbol).upper()
                execution=executor.execute(result,inst_id=inst,allow_demo_orders=True,
                    leverage=int(env.get("CHALLENGE_1_V2_LEVERAGE","1")))
                entry_signal = {**dict(result), "learning_experience_id": experience_id}
                entry_state = _persist_entry_state(client,executor.store,execution,entry_signal,
                    now_ms=int(datetime.now(timezone.utc).timestamp()*1000))
                if notifier is not None:
                    notifier.notify_async(
                        f"challenge1-v2:entry:{entry_state['position_id']}",
                        f"🚀 معامله جدید تأیید شد: {inst}\nجهت: {entry_state['side']}\n"
                        f"قیمت ورود: {entry_state['entry_price']}\nحد ضرر SL: {entry_state['initial_stop_loss']}\n"
                        f"هدف اول TP1: {format((Decimal(entry_state['entry_price']) + (Decimal(entry_state['entry_price']) - Decimal(entry_state['initial_stop_loss'])) * Decimal('1.2') if entry_state['side'] == 'LONG' else Decimal(entry_state['entry_price']) - (Decimal(entry_state['initial_stop_loss']) - Decimal(entry_state['entry_price'])) * Decimal('1.2')).normalize(), 'f')}\n"
                        f"شناسه موقعیت: {entry_state['position_id']}\nسفارش حفاظتی SL: فعال و تأییدشده",
                    )
                safe.update(execution_result=dict(execution),orders_submitted=True,mode="DEMO_AUTOPILOT",
                    trader_personality_profile=requested_personality,
                    trader_personality_active=bool(alpha_profile_active),
                    personality_execution_mode=(
                        "ALPHA_EASY_ENTRY_GROQ_STRICT_EXIT"
                        if alpha_profile_active else "BASELINE"
                    ))
            elif trading_active and requested_personality == "ALPHA" and not alpha_profile_active:
                safe["entry_skipped_reason"]="ALPHA_PROFILE_NOT_ACTIVE"
            elif trading_active and alpha_profile_active and safe.get("learning_memory_status") != "DECISION_RECORDED":
                safe["entry_skipped_reason"]="ALPHA_LEARNING_MEMORY_UNAVAILABLE"
            elif trading_active and alpha_profile_active and not alpha_candidate:
                safe["entry_skipped_reason"]="ALPHA_OPPORTUNITY_SCORE_OR_MARKET_PROOF_BELOW_THRESHOLD"
            elif (trading_active and not manage_only
                    and str(safe.get("signal") or "").upper() in {"LONG", "SHORT"} and not approved):
                safe["entry_skipped_reason"]="GROQ_APPROVAL_NOT_PRESENT"
            elif (trading_active and not manage_only
                    and str(safe.get("signal") or "").upper() in {"LONG", "SHORT"}
                    and demo_gate.get("approved") is not True):
                safe["entry_skipped_reason"]=str(demo_gate.get("status") or "DEMO_LEARNING_GATE_BLOCKED")
        except Exception as exc:
            # Only transient exchange/network failures count. NO_TRADE and data errors do not.
            api_error_kind = _blofin_api_error_kind(exc)
            if api_error_kind:
                api_error_count += 1
                last_api_error_kind = api_error_kind
                _save_api_error_streak(connection, api_error_count, api_error_kind)
                if api_error_count >= 3:
                    safe_mode_active = True
            # Preserve a sanitized, actionable provider/data error in the audit record.
            # Known adapters already emit credential-free messages; never serialize headers or env.
            detail = " ".join(str(exc).split())[:240]
            safe={"execution_profile":"CHALLENGE_1_V2","signal":"NO_TRADE",
                "status":"SAFE_MODE_API_ERROR" if safe_mode_active else ("API_ERROR" if api_error_kind else "DATA_BLOCKED"),
                "reason":f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__,
                "api_error_kind":api_error_kind,"api_error_count":api_error_count,
                "orders_submitted":False,"mode":"SAFE_MODE" if safe_mode_active else "DRY_RUN"}
            rejection = getattr(exc, "elliott_rejection_reason", None)
            snapshot = getattr(exc, "elliott_evidence_snapshot", None)
            if rejection:
                safe["elliott_rejection_reason"] = str(rejection)[:2000]
            if isinstance(snapshot, Mapping):
                safe["elliott_evidence_snapshot"] = dict(snapshot)
        finished_at=_utc_now()
        persist_result(connection,cycle_id=cycle_id,symbol=symbol,result=safe,
            started_at=started_at,finished_at=finished_at)
        rows.append({"symbol":symbol,**safe})
    connection.commit()
    blocked=sum(row.get("status")=="DATA_BLOCKED" for row in rows)
    submitted=any(bool(row.get("orders_submitted")) for row in rows)
    cycle_payload = {"cycle_id":cycle_id,"status":"CYCLE_COMPLETED" if not blocked else "CYCLE_PARTIAL",
        "mode":"DEMO_AUTOPILOT" if trading_active else "DRY_RUN","environment":"BLOFIN_DEMO",
        "trader_personality_profile":requested_personality,
        "trader_personality_active":bool(alpha_profile_active),
        "symbols":rows,"symbol_priority_order":list(ordered_symbols),"orders_submitted":submitted,"trade_executed":submitted,"decision_funnel":{"scanned":len(rows),"directional":sum(str(r.get("signal") or "").upper() in {"LONG","SHORT"} for r in rows),"gate_approved":sum((r.get("demo_learning_gate") or {}).get("approved") is True for r in rows),"orders_submitted":sum(bool(r.get("orders_submitted")) for r in rows),"daily_target":3,"daily_max":6}}
    # Heartbeat + funnel (2027-01-01 wake-up fix): every cycle records a
    # heartbeat row so dashboards can show FRESH/STALE honestly instead of
    # ambiguous IDLE. Failure here must never break the trading cycle.
    heartbeat_at = _utc_now()
    funnel = dict(cycle_payload.get("decision_funnel") or {})
    funnel["filled"] = sum(bool(r.get("orders_submitted")) for r in rows)
    funnel["no_trade"] = max(0, funnel.get("scanned", 0) - funnel.get("orders_submitted", 0))
    try:
        connection.execute("""CREATE TABLE IF NOT EXISTS robot_heartbeat (
            motor TEXT NOT NULL, cycle_id TEXT NOT NULL, heartbeat_at_utc TEXT NOT NULL,
            status TEXT NOT NULL, funnel_json TEXT NOT NULL,
            PRIMARY KEY (motor, cycle_id))""")
        connection.execute(
            "INSERT OR REPLACE INTO robot_heartbeat (motor,cycle_id,heartbeat_at_utc,status,funnel_json) VALUES (?,?,?,?,?)",
            ("MOTOR1_BLOFIN_DEMO", cycle_id, heartbeat_at, cycle_payload["status"],
             json.dumps(funnel, ensure_ascii=False, sort_keys=True)))
        connection.commit()
        heartbeat_recorded = True
    except Exception:
        heartbeat_recorded = False
    telegram_report_status = send_four_hour_telegram_summary(
        client, connection, cycle=cycle_payload, notifier=notifier
    )
    return {"cycle_id":cycle_id,"status":"CYCLE_COMPLETED" if not blocked else "CYCLE_PARTIAL",
        "telegram_report_status":telegram_report_status,
        "heartbeat":{"motor":"MOTOR1_BLOFIN_DEMO","at_utc":heartbeat_at,
            "recorded":heartbeat_recorded,"stale_after_minutes":45},
        "decision_funnel":funnel,
        "mode":"DEMO_AUTOPILOT" if trading_active else "DRY_RUN","environment":"BLOFIN_DEMO",
        "symbols":rows,"symbol_priority_order":list(ordered_symbols),"orders_submitted":submitted,"trade_executed":submitted,
        "safe_mode_active":safe_mode_active,"api_error_count":api_error_count,
        "open_position_limit":4,"position_limit_enforced":trading_active,
        "trader_personality_profile":requested_personality,
        "trader_personality_active":bool(alpha_profile_active),
        "entry_mode":"ALPHA_EASY_ENTRY_GROQ_STRICT_EXIT" if alpha_profile_active else ("EASY_DEMO_ENTRY_STRICT_EXIT" if easy_demo_entry_mode else "STANDARD"),
        "entry_gate_policy":{
            "opposed_4h":"ADVISORY" if easy_demo_entry_mode else "STANDARD",
            "btc_master_guard":"ADVISORY" if easy_demo_entry_mode else "STANDARD",
            "elliott_wave":"ADVISORY" if easy_demo_entry_mode else "STANDARD",
            "m15_candle_momentum":"ADVISORY" if easy_demo_entry_mode else "STANDARD",
            "m15_rsi_alignment":"ADVISORY" if easy_demo_entry_mode else "STANDARD",
            "hard_safety_gates":["fresh_market_data","funding_freshness","spread_cap",
                "atr_shock_cap","valid_stop_geometry","technical_reviewer_approval",
                "isolated_margin","isolated_max_1x","full_size_exchange_sl",
                "risk_per_trade_max_0_25pct","aggregate_risk_max_0_5pct",
                "margin_usage_max_10pct","four_position_capacity","same_candle_idempotency"],
        },
        "risk_policy":{"risk_per_trade_pct":0.0025,"max_aggregate_risk_pct":0.005,
            "daily_loss_limit_pct":0.01,"max_margin_usage_pct":0.10,
            "leverage":int(env.get("CHALLENGE_1_V2_LEVERAGE","1")),"max_leverage":1,
            "max_concurrent_positions":4,"min_reward_risk":1.8},
        "tpsl_verified":trading_active,"exit_manager":exit_summary,
        "ai_reviews_performed":any(bool(row.get("ai_reviews")) for row in rows),
        "ai_model_policy":{"provider":"Groq","primary_model":GROQ_DEFAULT_MODEL,
            "fallback_model":GROQ_FALLBACK_MODEL,"allowlist":sorted(GROQ_ALLOWED_MODELS)},
        "persistence":"TURSO"}


def main() -> int:
    errors=preflight_errors()
    if errors:
        print(json.dumps({"status":"SKIPPED_OR_BLOCKED","reasons":errors,"orders_submitted":False}))
        return 0 if errors==["CHALLENGE_1_V2_DEMO_AUTOPILOT_ENABLED must be true"] else 2
    try:
        from .database import connect_database,storage_backend
        if storage_backend()!="TURSO_CLOUD_SQLITE": raise RuntimeError("Turso persistence is required")
        from .blofin_demo_readonly import BloFinDemoReadOnly
        trading_active=_enabled(os.environ.get("CHALLENGE_1_V2_DEMO_AUTOPILOT_ENABLED")) and _enabled(os.environ.get("BLOFIN_DEMO_TRADING_ENABLED"))
        market_client=BloFinDemoReadOnly()
        executor=None
        if trading_active:
            from .blofin_demo_executor import BloFinDemoExecutor,BloFinDemoTradeClient
            executor=BloFinDemoExecutor(client=BloFinDemoTradeClient(),policy=build_v2_demo_risk_policy())
            executor.recover_unresolved_orders_from_journal()
            market_client=executor.client
        connection=connect_database()
        try:
            payload=run_cycle(market_client,connection,executor=executor)
        finally:
            connection.close()
        print(json.dumps(payload,ensure_ascii=False,sort_keys=True,default=str))
        return 0 if payload["status"]=="CYCLE_COMPLETED" else 3
    except Exception as exc:
        detail = " ".join(str(exc).split())[:240]
        for secret in (os.getenv("TURSO_AUTH_TOKEN", ""), os.getenv("BLOFIN_DEMO_TRADE_API_SECRET", ""),
                       os.getenv("BLOFIN_DEMO_TRADE_PASSPHRASE", "")):
            if secret:
                detail = detail.replace(secret, "[REDACTED]")
        detail = re.sub(r"(?i)(?:libsql|https?)://\S+", "[ENDPOINT_REDACTED]", detail)
        detail = re.sub(r"(?i)(authorization|token|password|secret)\s*[:=]\s*[^,\s]+",
                        r"\1=[REDACTED]", detail)
        print(json.dumps({
            "status":"ERROR","error_type":type(exc).__name__,
            "error_detail":detail[:240],"orders_submitted":False,
        }))
        return 1


if __name__=="__main__":
    raise SystemExit(main())
