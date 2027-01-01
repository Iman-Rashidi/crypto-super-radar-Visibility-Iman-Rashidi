"""GAP-05: dashboard heartbeat separate from worker heartbeat and data age.

Evidence today: staging worker writes ``robot_heartbeat`` (45m STALE rule in
heartbeat_funnel.py) but nothing on main/staging reads it for the dashboard,
and web_app stamps ``heartbeat_at_utc = now() / ALIVE`` at render time -- a
dashboard can look alive while the worker is dead and data is hours old.

Rule enforced here: LIVE requires ALL of (1) a fresh successful fetch from
the live source, (2) a fresh dashboard heartbeat, (3) a fresh worker
heartbeat, (4) fresh last-data timestamp. Stored/cached data alone can
never be LIVE -- at best STALE. Fetch failure / no dashboard heartbeat is
DISCONNECTED, however fresh the stored rows look.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

DASHBOARD_FRESH_SECONDS = 90          # dashboard process/fetch loop cadence
WORKER_LIVE_SECONDS = 20 * 60         # 15m cron + slack
WORKER_STALE_SECONDS = 45 * 60        # matches heartbeat_funnel.STALE_AFTER_SECONDS
DATA_LIVE_SECONDS = 20 * 60
FUTURE_TOLERANCE_SECONDS = 300


def _age(now: datetime, ts: Optional[datetime]) -> Optional[float]:
    return None if ts is None else (now - ts.astimezone(timezone.utc)).total_seconds()


def classify(*, now: Optional[datetime] = None,
             dashboard_heartbeat_at: Optional[datetime] = None,
             worker_heartbeat_at: Optional[datetime] = None,
             last_data_at: Optional[datetime] = None,
             fetch_ok: Optional[bool] = None,
             source: str = "live") -> dict[str, Any]:
    """source: 'live' for a just-fetched payload, 'stored'/'cache' for rows
    read back from storage. fetch_ok=None means no fetch was attempted."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ages = {"dashboard_age_seconds": _age(now, dashboard_heartbeat_at),
            "worker_age_seconds": _age(now, worker_heartbeat_at),
            "data_age_seconds": _age(now, last_data_at)}
    reasons: list[str] = []

    def out(status: str) -> dict[str, Any]:
        return {"status": status, "is_live": status == "LIVE",
                "last_data_at_utc": last_data_at.astimezone(timezone.utc).isoformat() if last_data_at else None,
                "worker_heartbeat_at_utc": worker_heartbeat_at.astimezone(timezone.utc).isoformat() if worker_heartbeat_at else None,
                "dashboard_heartbeat_at_utc": dashboard_heartbeat_at.astimezone(timezone.utc).isoformat() if dashboard_heartbeat_at else None,
                **{k: (round(v) if v is not None else None) for k, v in ages.items()},
                "source": source, "reasons": reasons}

    for name, age in ages.items():
        if age is not None and age < -FUTURE_TOLERANCE_SECONDS:
            reasons.append(f"{name} is in the future; timestamp untrusted")
            return out("DISCONNECTED" if name.startswith("dashboard") else "STALE")

    # DISCONNECTED: we cannot currently reach/serve live data at all.
    if fetch_ok is False:
        reasons.append("live fetch failed; showing last known data only" if last_data_at
                       else "live fetch failed and no stored data")
        return out("DISCONNECTED")
    if dashboard_heartbeat_at is None or ages["dashboard_age_seconds"] > DASHBOARD_FRESH_SECONDS:
        reasons.append("dashboard heartbeat missing/stale: dashboard process or fetch loop is down")
        return out("DISCONNECTED")
    if last_data_at is None and worker_heartbeat_at is None:
        reasons.append("no data and no worker heartbeat ever recorded")
        return out("DISCONNECTED")

    # From here the dashboard is up; anything short of fully fresh is STALE.
    if source != "live" or fetch_ok is not True:
        reasons.append("stored/cached data alone is never LIVE")
        return out("STALE")
    if worker_heartbeat_at is None:
        reasons.append("no worker heartbeat recorded; worker may never have run")
        return out("STALE")
    if ages["worker_age_seconds"] > WORKER_STALE_SECONDS:
        reasons.append(f"worker heartbeat {round(ages['worker_age_seconds']/60)}m old "
                       f"(>{WORKER_STALE_SECONDS//60}m): worker stopped/asleep")
        return out("STALE")
    if ages["worker_age_seconds"] > WORKER_LIVE_SECONDS:
        reasons.append("worker heartbeat older than one cron interval + slack (delayed)")
        return out("STALE")
    if last_data_at is None:
        reasons.append("worker alive but no data timestamp")
        return out("STALE")
    if ages["data_age_seconds"] > DATA_LIVE_SECONDS:
        reasons.append(f"last data {round(ages['data_age_seconds']/60)}m old: delayed/stale feed")
        return out("STALE")
    reasons.append("fresh fetch + fresh dashboard/worker heartbeats + fresh data")
    return out("LIVE")


class DashboardHeartbeat:
    """Stateful tracker with injectable clock (tests simulate stop/delay/
    disconnect/recovery without sleeping). Dashboard beats on every serve/
    fetch attempt; worker/data timestamps only move on a successful fetch
    that actually carries them -- a failed fetch never refreshes them."""

    def __init__(self) -> None:
        self.dashboard_heartbeat_at: Optional[datetime] = None
        self.worker_heartbeat_at: Optional[datetime] = None
        self.last_data_at: Optional[datetime] = None
        self.fetch_ok: Optional[bool] = None
        self.transitions: list[dict[str, Any]] = []
        self._last_status: Optional[str] = None

    def beat(self, now: datetime) -> None:
        self.dashboard_heartbeat_at = now

    def record_fetch(self, now: datetime, *, ok: bool,
                     worker_heartbeat_at: Optional[datetime] = None,
                     last_data_at: Optional[datetime] = None) -> dict[str, Any]:
        self.beat(now)
        self.fetch_ok = ok
        if ok:
            if worker_heartbeat_at is not None:
                self.worker_heartbeat_at = worker_heartbeat_at
            if last_data_at is not None:
                self.last_data_at = last_data_at
        return self.snapshot(now)

    def snapshot(self, now: datetime, *, source: str = "live") -> dict[str, Any]:
        result = classify(now=now, dashboard_heartbeat_at=self.dashboard_heartbeat_at,
                          worker_heartbeat_at=self.worker_heartbeat_at,
                          last_data_at=self.last_data_at, fetch_ok=self.fetch_ok,
                          source=source)
        if result["status"] != self._last_status:
            self.transitions.append({"at_utc": now.astimezone(timezone.utc).isoformat(),
                                     "from": self._last_status, "to": result["status"]})
            self._last_status = result["status"]
        result["transitions"] = list(self.transitions)
        return result
