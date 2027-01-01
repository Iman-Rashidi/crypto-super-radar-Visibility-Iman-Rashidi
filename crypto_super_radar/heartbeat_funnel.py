"""Heartbeat + decision-funnel primitives for the scheduled demo worker.

Pure, dependency-free helpers written for the 2027-01-01 keep-awake fix.
They never place orders and never read secrets. The worker records one
heartbeat row per cycle; the dashboard must show STALE (red) when the last
heartbeat is older than 45 minutes instead of an ambiguous IDLE.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

STALE_AFTER_SECONDS = 45 * 60
CRON_MINUTES = (7, 22, 37, 52)


def cycle_idempotency_key(motor: str, symbol: str, bucket_start_utc: datetime) -> str:
    """Deterministic key so overlapping/duplicate cycles cannot double-order."""
    stamp = bucket_start_utc.astimezone(timezone.utc).strftime("%Y%m%dT%H%M")
    raw = f"{motor}|{symbol.upper()}|{stamp}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def heartbeat_status(last_heartbeat_utc: Optional[datetime], *, now: Optional[datetime] = None) -> dict[str, Any]:
    """Freshness verdict for the dashboard. Missing heartbeat is STALE, never IDLE."""
    now = now or datetime.now(timezone.utc)
    if last_heartbeat_utc is None:
        return {"status": "STALE", "age_seconds": None, "reason_fa": "قلب‌تپی ثبت نشده است؛ ربات خواب یا خراب است."}
    age = (now - last_heartbeat_utc.astimezone(timezone.utc)).total_seconds()
    if age < -300:
        return {"status": "STALE", "age_seconds": round(age), "reason_fa": "زمان قلب‌تپ در آینده است؛ داده قابل اعتماد نیست."}
    if age > STALE_AFTER_SECONDS:
        return {"status": "STALE", "age_seconds": round(age),
                "reason_fa": f"آخرین چرخه {round(age/60)} دقیقه پیش بوده؛ ربات خواب یا خراب است."}
    return {"status": "FRESH", "age_seconds": round(age), "reason_fa": "قلب‌تپ تازه است."}


def decision_funnel(counts: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise one cycle's funnel; every stage must be a non-negative int."""
    stages = ("scanned", "directional", "gate_approved", "order_submitted", "filled")
    out: dict[str, int] = {}
    for stage in stages:
        value = counts.get(stage, 0)
        out[stage] = max(0, int(value)) if isinstance(value, (int, float)) and value == value else 0
    # A later stage can never exceed an earlier one; clamp instead of lying.
    for prev, cur in zip(stages, stages[1:]):
        out[cur] = min(out[cur], out[prev])
    out["no_trade"] = out["scanned"] - out["order_submitted"]
    return out


def telegram_worthy(event: str, *, heartbeat_age_seconds: Optional[float] = None) -> bool:
    """Telegram only on trade, error, or stale heartbeat — never per scan."""
    if event in {"ORDER_SUBMITTED", "ORDER_FILLED", "POSITION_CLOSED", "CYCLE_ERROR"}:
        return True
    if event == "HEARTBEAT_STALE":
        return heartbeat_age_seconds is None or heartbeat_age_seconds > STALE_AFTER_SECONDS
    return False


def ai_call_allowed(deterministic_passed: bool, *, calls_today: int, daily_cap: int) -> bool:
    """Quota protection: supervisors are called only after deterministic filters pass."""
    return bool(deterministic_passed) and calls_today < max(0, daily_cap)
