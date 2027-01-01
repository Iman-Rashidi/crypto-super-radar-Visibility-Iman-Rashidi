"""Mega Demo Trader safety/learning core (2027-01-01).

Pure, deterministic, side-effect free.  It never reads secrets, never talks
to an exchange and never submits an order.  Executors (BloFin Demo,
Deribit Testnet, Bybit Demo, Paper) must ask this module first and may
only proceed on ``approved=True`` after their own account/host checks.

Built from the full Notion audit (57 pages).  Every recurring fault found
there maps to a named gate below; see docs/MEGA_DEMO_TRADER_FAULTS_FA.md.
Real-money environments are hard-blocked here unconditionally.
"""
from __future__ import annotations

import hashlib
import math
from typing import Any, Mapping, Sequence

from .demo_learning_gate import evaluate_executor_gate
from .demo_learning_policy import evaluate_demo_learning_entry

MEGA_VERSION = "MEGA_DEMO_2027_01_01_V1"
DEMO_ENVIRONMENTS = frozenset({"demo", "testnet", "paper"})

# Copy-trader (Motor 2) hard caps from Notion roadmap.
COPY_MAX_POSITIONS = 3
COPY_MAX_LEADERS = 5
COPY_MIN_ELIGIBLE_LEADERS = 2
COPY_FACTOR = 0.25
COPY_MAX_NOTIONAL_USD = 50.0
COPY_MAX_EFFECTIVE_LEVERAGE = 3.0

FAULT_REGISTRY: tuple[dict[str, str], ...] = (
    {"id": "F01", "fault_fa": "استراتژی سودده اثبات نشده بود (۴۷۷ معامله، برد ۳۴٫۸٪، زیان ۹۳٫۴۸)", "fix": "backtest_gate: sample>=100, expectancy>0, PF>=1.2 before any scale-up; real money blocked"},
    {"id": "F02", "fault_fa": "فیلترهای زیاد و هم‌بسته، ورود دیر و تعقیب قیمت", "fix": "trend+pullback+trigger score>=65, EMA distance<=1.5%, Elliott research-only"},
    {"id": "F03", "fault_fa": "بازار رنج با استراتژی روند معامله می‌شد", "fix": "range/unknown regime = NO_TRADE"},
    {"id": "F04", "fault_fa": "پوزیشن‌های هم‌جهت هم‌بسته روی آلت‌ها", "fix": "max 2 same-direction (Motor1), max 3 copy positions, correlation cap"},
    {"id": "F05", "fault_fa": "SLهای پیاپی و سود واقعی کمتر از RR اسمی (کارمزد/اسپرد/فاندینگ)", "fix": "net RR>=1.8 after costs, risk<=0.25%, daily loss 1%, mandatory TP/SL"},
    {"id": "F06", "fault_fa": "ناظر گاهی صدا زده نمی‌شد (NOT_CALLED) ولی ورود انجام می‌شد", "fix": "zero available supervisors = scan continues, no new entry; NOT_CALLED is telemetry"},
    {"id": "F07", "fault_fa": "ناظرها وظیفه جدا نداشتند و اختلاف/وتوی تکراری می‌ساختند", "fix": "3 separate mandates; out-of-scope veto ignored+logged; in-scope veto -> shadow trade"},
    {"id": "F08", "fault_fa": "کمبود توکن/سهمیه ناظر مثل وتوی بازار رفتار می‌کرد", "fix": "TOKEN_LOW/RATE_LIMITED/ERROR != veto; >=1 approval enough in Demo"},
    {"id": "F09", "fault_fa": "عملکرد APPROVED/VETO ناظر سنجیده نشده بود", "fix": "shadow_trade_required on veto; supervisor scorecard builder"},
    {"id": "F10", "fault_fa": "خطای داده/شبکه به‌اشتباه «رهبر واجد شرایط نیست» گزارش شد", "fix": "SAFE_HOLD_ON_DATA_ERROR distinct from NO_ELIGIBLE_LEADER"},
    {"id": "F11", "fault_fa": "داده کهنه/اسپرد بالا/فاندینگ شلوغ", "fix": "data age<=120s, spread<=8bps, funding quality in score+hard gates"},
    {"id": "F12", "fault_fa": "قفل قدیمی (stale lease) بعد از timeout و SAFE_HOLD مبهم", "fix": "lock_recovery_decision: expired+inactive>5m+flat+no open orders+no unresolved intents only"},
    {"id": "F13", "fault_fa": "وضعیت مبهم سفارش / خطر سفارش تکراری", "fix": "ambiguous state blocks entry; deterministic idempotency key; reconcile first"},
    {"id": "F14", "fault_fa": "workflow کپی روی شاخه جدا بود و cron نداشت؛ اجرا خودکار نبود", "fix": "scheduler_health: cron only counts on default branch; heartbeat staleness alarm"},
    {"id": "F15", "fault_fa": "Render خواب، heartbeat قدیمی، داشبورد فعال ولی چرخه کامل نه", "fix": "heartbeat age gate + decision funnel (scanned->approved->submitted->filled)"},
    {"id": "F16", "fault_fa": "Turso سهمیه خواندن تمام و مسدود شد", "fix": "db_quota state distinct; SAFE_HOLD on DB error, never fabricate PnL"},
    {"id": "F17", "fault_fa": "اعتبارنامه دمو نبود (BYBIT_DEMO_CREDENTIALS_MISSING) و خطای ثانویه ماسک شد", "fix": "credentials_missing is its own status; secondary errors preserved, not masked"},
    {"id": "F18", "fault_fa": "چند موتور/نسخه/پروفایل، مسئول هر معامله نامشخص", "fix": "every decision carries engine, policy_version, commit/profile fields in funnel"},
    {"id": "F19", "fault_fa": "دفترکل Paper و BloFin Demo قاطی و PnL از ردیف سفارش خوانده می‌شد", "fix": "ledger separation; PnL only from closed positions, never order rows"},
    {"id": "F20", "fault_fa": "خروج حفاظتی/زمانی ممکن بود پشت تأیید ناظر بماند", "fix": "protective_exits_blocked=False always; exits bypass supervisors"},
    {"id": "F21", "fault_fa": "ربات دیربه‌دیر معامله می‌کرد؛ هدف چند معامله دمو در روز", "fix": "daily pacing target 3, max 6, 45m cooldown, quality gates never lowered to force trades"},
    {"id": "F22", "fault_fa": "کپی‌تریدر: سقف‌ها (۰٫۲۵x، ۵۰$، ۳ پوزیشن، اهرم ۳، ۵ رهبر، FIRE با >=۲ رهبر)", "fix": "copy_trade_gate enforces all caps + data-error distinction"},
    {"id": "F23", "fault_fa": "حافظه/استارت Render و CI طولانی/ناموفق", "fix": "health payload is O(1) counters; no heavy imports in this core; tests are standalone"},
    {"id": "F24", "fault_fa": "ادعای سود/فعال‌بودن بدون شاهد Fill و PnL بسته‌شده", "fix": "funnel requires submitted/filled counts; approved != traded != profitable"},
)


def _num(value: Any, default: float = 0.0) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return n if math.isfinite(n) else default


def idempotency_key(*, engine: str, symbol: str, direction: str,
                    signal_id: str, cycle_id: str) -> str:
    raw = f"{engine}|{symbol}|{direction}|{signal_id}|{cycle_id}".upper()
    return "mega-" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def lock_recovery_decision(*, lease_expired: bool, worker_inactive_minutes: float,
                           account_flat: bool, open_orders: int,
                           unresolved_intents: int) -> dict[str, Any]:
    """Fail-closed stale-lock recovery (F12). Never clears blindly."""
    checks = {
        "lease_expired": lease_expired is True,
        "worker_inactive_over_5m": _num(worker_inactive_minutes) > 5,
        "account_flat": account_flat is True,
        "no_open_orders": int(_num(open_orders, 99)) == 0,
        "no_unresolved_intents": int(_num(unresolved_intents, 99)) == 0,
    }
    recover = all(checks.values())
    return {"recover_lock": recover,
            "status": "RECOVER_STALE_LOCK" if recover else "SAFE_HOLD_LOCK_AMBIGUOUS",
            "checks": checks}


def scheduler_health(*, branch: str, default_branch: str, has_cron: bool,
                     heartbeat_age_seconds: float) -> dict[str, Any]:
    """F14/F15: scheduled workflows only run from the default branch."""
    cron_effective = bool(has_cron) and branch == default_branch
    stale = _num(heartbeat_age_seconds, 999999) > 900
    return {"cron_effective": cron_effective, "heartbeat_stale": stale,
            "status": "SCHEDULER_OK" if cron_effective and not stale else
                      "SCHEDULER_NOT_EFFECTIVE_OR_STALE",
            "scan_continues": True}


def copy_trade_gate(*, environment: str, data_error: bool,
                    eligible_leaders: int, open_positions: int,
                    notional_usd: float, effective_leverage: float,
                    copy_factor: float = COPY_FACTOR) -> dict[str, Any]:
    """Motor-2 copy caps; data error is never 'no eligible leader' (F10/F22)."""
    env = str(environment or "").strip().lower()
    if env not in DEMO_ENVIRONMENTS:
        return {"approved": False, "status": "NOT_DEMO_TESTNET_OR_PAPER"}
    if data_error:
        return {"approved": False, "status": "SAFE_HOLD_ON_DATA_ERROR",
                "leader_decisions_recorded": False, "orders_submitted": 0}
    blocks: list[str] = []
    if int(_num(eligible_leaders)) < COPY_MIN_ELIGIBLE_LEADERS:
        blocks.append("NO_ELIGIBLE_LEADER_MIN_2")
    if int(_num(open_positions, 99)) >= COPY_MAX_POSITIONS:
        blocks.append("MAX_3_POSITIONS")
    if _num(notional_usd, 9999) > COPY_MAX_NOTIONAL_USD:
        blocks.append("NOTIONAL_ABOVE_50_USD")
    if _num(effective_leverage, 99) > COPY_MAX_EFFECTIVE_LEVERAGE:
        blocks.append("EFFECTIVE_LEVERAGE_ABOVE_3X")
    if _num(copy_factor, 99) > COPY_FACTOR:
        blocks.append("COPY_FACTOR_ABOVE_0_25")
    return {"approved": not blocks, "status": "FIRE_DEMO_COPY" if not blocks else "NO_TRADE_COPY_GATE",
            "hard_blocks": blocks, "orders_submitted": 0}


def backtest_gate(*, closed_trades: int, expectancy_usd: float,
                  profit_factor: float, max_drawdown_pct: float) -> dict[str, Any]:
    """F01: scale-up evidence gate. Passing never enables real money here."""
    checks = {"sample_at_least_100": int(_num(closed_trades)) >= 100,
              "expectancy_positive": _num(expectancy_usd) > 0,
              "profit_factor_at_least_1_2": _num(profit_factor) >= 1.2,
              "drawdown_within_10pct": _num(max_drawdown_pct, 99) <= 10}
    return {"evidence_ok": all(checks.values()), "checks": checks,
            "real_money_enabled": False,
            "status": "DEMO_EVIDENCE_OK" if all(checks.values()) else "DEMO_LEARNING_CONTINUES"}


def closed_position_pnl(positions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """F19: PnL from closed positions only; order rows are ignored."""
    closed = [p for p in positions if str(p.get("status", "")).upper() == "CLOSED"]
    pnl = sum(_num(p.get("closed_pnl_usd")) for p in closed)
    wins = sum(1 for p in closed if _num(p.get("closed_pnl_usd")) > 0)
    return {"closed_positions": len(closed), "wins": wins,
            "losses": len(closed) - wins, "closed_pnl_usd": round(pnl, 4),
            "source": "closed_positions_only"}


def decision_funnel(*, engine: str, scanned: int, data_ok: int, scored: int,
                    supervisor_called: int, approved: int, submitted: int,
                    filled: int, no_trade_reasons: Mapping[str, int] | None = None,
                    commit: str = "", profile: str = "") -> dict[str, Any]:
    """F15/F18/F24: one honest funnel per cycle; approved != filled."""
    return {"mega_version": MEGA_VERSION, "engine": engine, "commit": commit,
            "profile": profile, "scanned": int(scanned), "data_ok": int(data_ok),
            "scored": int(scored), "supervisor_called": int(supervisor_called),
            "approved": int(approved), "submitted": int(submitted),
            "filled": int(filled),
            "no_trade_reasons": dict(no_trade_reasons or {})}


def mega_evaluate(record: Mapping[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Single entry point for Motor-1 executors (demo learning gate)."""
    result = evaluate_executor_gate(record, **kwargs)
    result["mega_version"] = MEGA_VERSION
    result["real_money_enabled"] = False
    result["protective_exits_blocked"] = False
    return result


__all__ = ["MEGA_VERSION", "FAULT_REGISTRY", "idempotency_key",
           "lock_recovery_decision", "scheduler_health", "copy_trade_gate",
           "backtest_gate", "closed_position_pnl", "decision_funnel",
           "mega_evaluate", "evaluate_demo_learning_entry"]
