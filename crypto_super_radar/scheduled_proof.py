"""GAP-04: prove scheduled Motor-1 runs actually produced cycles.

Today (staging 43e137a / main 4acdb70) ``challenge1_v2_autopilot`` sets
``cycle_id = uuid.uuid4().hex`` and never records ``GITHUB_RUN_ID``, so a
GitHub Actions run can only be matched to a persisted cycle by time window.
This module (a) matches runs to cycles honestly -- EXACT only when the cycle
carries the run id, TIME_WINDOW only when exactly one unclaimed cycle starts
inside the window, AMBIGUOUS/UNMATCHED otherwise -- (b) guards against
duplicate/overlapping dispatches, and (c) gives a verdict on 3 consecutive
scheduled runs. Pure stdlib, no orders, no secrets, no network.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence

EXPECTED_INTERVAL_MIN = 15.0          # cron 7,22,37,52 on origin/main
MAX_CONSECUTIVE_GAP_MIN = 23.0        # >23m at 15m cadence => a slot was missed
MIN_RUN_GAP_MIN = 10.0                # closer than this => duplicate dispatch
DEFAULT_MATCH_WINDOW_MIN = 20.0       # worker timeout is 15m + checkout/tests
OK_CYCLE_STATUSES = {"CYCLE_COMPLETED", "CYCLE_PARTIAL"}
_CYCLE_ID_RE = re.compile(r"^gh(?P<run>\d+)-a(?P<attempt>\d+)(?:-(?P<rest>.+))?$")


def parse_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def build_cycle_id(github_run_id: int | str, run_attempt: int = 1, suffix: str = "") -> str:
    """Deterministic cycle id embedding the run id (the GAP-04 fix to adopt
    in the worker: ``cycle_id = build_cycle_id(os.environ['GITHUB_RUN_ID'],
    os.environ.get('GITHUB_RUN_ATTEMPT', 1))`` instead of uuid4)."""
    rid = str(github_run_id).strip()
    if not rid.isdigit():
        raise ValueError(f"github_run_id must be numeric, got {github_run_id!r}")
    base = f"gh{rid}-a{max(1, int(run_attempt))}"
    return f"{base}-{suffix}" if suffix else base


def run_id_from_cycle_id(cycle_id: str) -> Optional[int]:
    m = _CYCLE_ID_RE.match(str(cycle_id or ""))
    return int(m.group("run")) if m else None


@dataclass(frozen=True)
class WorkflowRun:
    run_id: int
    event: str                                   # schedule|workflow_dispatch|push
    created_at: datetime
    status: str = "completed"                    # queued|in_progress|completed
    conclusion: Optional[str] = "success"        # success|failure|cancelled|skipped
    head_branch: str = ""
    workflow: str = ""
    run_attempt: int = 1
    updated_at: Optional[datetime] = None

    @classmethod
    def from_github(cls, raw: Mapping[str, Any]) -> "WorkflowRun":
        return cls(
            run_id=int(raw["id"]), event=str(raw.get("event", "")),
            created_at=parse_ts(raw.get("created_at")) or datetime.now(timezone.utc),
            status=str(raw.get("status", "")), conclusion=raw.get("conclusion"),
            head_branch=str(raw.get("head_branch", "")), workflow=str(raw.get("name", "")),
            run_attempt=int(raw.get("run_attempt", 1) or 1),
            updated_at=parse_ts(raw.get("updated_at")),
        )


@dataclass(frozen=True)
class CycleRecord:
    cycle_id: str
    started_at: datetime
    finished_at: Optional[datetime] = None
    status: str = "CYCLE_COMPLETED"
    github_run_id: Optional[int] = None          # set once worker records it

    @property
    def effective_run_id(self) -> Optional[int]:
        return self.github_run_id or run_id_from_cycle_id(self.cycle_id)


@dataclass
class Match:
    run_id: int
    cycle_id: Optional[str]
    proof: str                                   # EXACT|TIME_WINDOW|AMBIGUOUS|UNMATCHED
    delta_seconds: Optional[float] = None
    candidates: list[str] = field(default_factory=list)
    reason: str = ""


def match_runs_to_cycles(runs: Sequence[WorkflowRun], cycles: Sequence[CycleRecord],
                         *, window_minutes: float = DEFAULT_MATCH_WINDOW_MIN) -> list[Match]:
    """One cycle can prove at most one run; ambiguity is reported, never guessed."""
    ordered_runs = sorted(runs, key=lambda r: r.created_at)
    claimed: set[str] = set()
    by_run_id: dict[int, list[CycleRecord]] = {}
    for c in cycles:
        if c.effective_run_id is not None:
            by_run_id.setdefault(c.effective_run_id, []).append(c)
    matches: list[Match] = []
    for idx, run in enumerate(ordered_runs):
        exact = [c for c in by_run_id.get(run.run_id, []) if c.cycle_id not in claimed]
        if len(exact) == 1:
            c = exact[0]; claimed.add(c.cycle_id)
            matches.append(Match(run.run_id, c.cycle_id, "EXACT",
                                 (c.started_at - run.created_at).total_seconds(),
                                 [c.cycle_id], "cycle carries this github_run_id"))
            continue
        if len(exact) > 1:
            matches.append(Match(run.run_id, None, "AMBIGUOUS", None,
                                 [c.cycle_id for c in exact],
                                 "multiple cycles claim the same run id (duplicate execution)"))
            continue
        lo = run.created_at - timedelta(minutes=2)
        hi = run.created_at + timedelta(minutes=window_minutes)
        if idx + 1 < len(ordered_runs):  # window must not swallow the next run's cycle
            hi = min(hi, ordered_runs[idx + 1].created_at)
        cands = [c for c in cycles if c.cycle_id not in claimed and c.effective_run_id is None
                 and lo <= c.started_at <= hi]
        if len(cands) == 1:
            c = cands[0]; claimed.add(c.cycle_id)
            matches.append(Match(run.run_id, c.cycle_id, "TIME_WINDOW",
                                 (c.started_at - run.created_at).total_seconds(),
                                 [c.cycle_id], "unique unclaimed cycle inside window; not exact proof"))
        elif len(cands) > 1:
            matches.append(Match(run.run_id, None, "AMBIGUOUS", None,
                                 [c.cycle_id for c in cands],
                                 "multiple cycles in window; cannot attribute without run id"))
        else:
            matches.append(Match(run.run_id, None, "UNMATCHED", None, [],
                                 "no cycle started inside the match window"))
    return matches


def duplicate_guard(runs: Sequence[WorkflowRun], cycles: Sequence[CycleRecord] = (),
                    *, min_gap_minutes: float = MIN_RUN_GAP_MIN) -> list[str]:
    """Violations of the concurrency contract (group + cancel-in-progress:false
    should serialise runs; duplicates mean dispatch happened twice)."""
    problems: list[str] = []
    seen: set[int] = set()
    for r in runs:
        if r.run_id in seen:
            problems.append(f"duplicate run_id {r.run_id}")
        seen.add(r.run_id)
    ordered = sorted(runs, key=lambda r: r.created_at)
    for prev, cur in zip(ordered, ordered[1:]):
        gap = (cur.created_at - prev.created_at).total_seconds() / 60
        if 0 <= gap < min_gap_minutes:
            problems.append(f"runs {prev.run_id} and {cur.run_id} only {gap:.1f}m apart "
                            f"(<{min_gap_minutes}m): duplicate dispatch suspected")
        if prev.updated_at and cur.created_at < prev.updated_at and prev.status != "completed":
            problems.append(f"run {cur.run_id} started before run {prev.run_id} finished: overlap")
    cyc_seen: set[str] = set()
    run_claims: dict[int, list[str]] = {}
    for c in cycles:
        if c.cycle_id in cyc_seen:
            problems.append(f"duplicate cycle_id {c.cycle_id}")
        cyc_seen.add(c.cycle_id)
        if c.effective_run_id is not None:
            run_claims.setdefault(c.effective_run_id, []).append(c.cycle_id)
    for rid, ids in run_claims.items():
        if len(ids) > 1:
            problems.append(f"run {rid} produced {len(ids)} cycles {ids}: duplicate execution")
    return problems


class DuplicateGuard:
    """In-process claim guard: first claim of a run/cycle wins, rest rejected."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: set[int] = set()
        self._cycles: set[str] = set()

    def claim(self, run_id: int, cycle_id: str) -> bool:
        with self._lock:
            if run_id in self._runs or cycle_id in self._cycles:
                return False
            self._runs.add(run_id); self._cycles.add(cycle_id)
            return True


def verdict_three_consecutive(runs: Sequence[WorkflowRun], cycles: Sequence[CycleRecord],
                              *, require_exact: bool = False,
                              max_gap_minutes: float = MAX_CONSECUTIVE_GAP_MIN) -> dict[str, Any]:
    """PASS only if the 3 latest scheduled runs are consecutive (no missed
    slot), each concluded success, each matched to an OK cycle, no duplicates.
    Dispatcher (schedule) runs should be passed with their worker cycles, or
    worker runs directly -- event must be 'schedule' to count as scheduled."""
    scheduled = sorted((r for r in runs if r.event == "schedule"), key=lambda r: r.created_at)
    problems = duplicate_guard(scheduled, cycles)
    if len(scheduled) < 3:
        return {"verdict": "INSUFFICIENT", "scheduled_runs": len(scheduled),
                "reasons": [f"only {len(scheduled)} scheduled run(s), need 3"], "problems": problems}
    last3 = scheduled[-3:]
    matches = {m.run_id: m for m in match_runs_to_cycles(last3, cycles)}
    cycle_by_id = {c.cycle_id: c for c in cycles}
    reasons: list[str] = []
    for prev, cur in zip(last3, last3[1:]):
        gap = (cur.created_at - prev.created_at).total_seconds() / 60
        if gap > max_gap_minutes:
            reasons.append(f"gap {gap:.1f}m between runs {prev.run_id}->{cur.run_id} "
                           f"(>{max_gap_minutes}m): missed scheduled slot, not consecutive")
    rows = []
    for run in last3:
        m = matches[run.run_id]
        cyc = cycle_by_id.get(m.cycle_id or "")
        ok = (run.status == "completed" and run.conclusion == "success"
              and m.proof in ({"EXACT"} if require_exact else {"EXACT", "TIME_WINDOW"})
              and cyc is not None and cyc.status in OK_CYCLE_STATUSES)
        if run.conclusion != "success":
            reasons.append(f"run {run.run_id} conclusion={run.conclusion!r} status={run.status!r}")
        if m.proof not in ({"EXACT"} if require_exact else {"EXACT", "TIME_WINDOW"}):
            reasons.append(f"run {run.run_id} proof={m.proof}: {m.reason}")
        if cyc is not None and cyc.status not in OK_CYCLE_STATUSES:
            reasons.append(f"cycle {cyc.cycle_id} status={cyc.status!r}")
        rows.append({"run_id": run.run_id, "created_at": run.created_at.isoformat(),
                     "conclusion": run.conclusion, "cycle_id": m.cycle_id,
                     "proof": m.proof, "ok": ok})
    verdict = "PASS" if not reasons and not problems and all(r["ok"] for r in rows) else "FAIL"
    return {"verdict": verdict, "runs": rows, "reasons": reasons, "problems": problems,
            "proof_level": "EXACT" if all(r["proof"] == "EXACT" for r in rows) else "TIME_WINDOW"}
