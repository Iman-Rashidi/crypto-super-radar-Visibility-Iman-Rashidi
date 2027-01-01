"""GAP-02: idempotent POSITION_CLOSED event + final-outcome recording.

Standalone repair module for Motor 1 (BloFin Demo, staging 43e137a).
It does not connect to any exchange and submits no orders.

Why this exists (inspected at 43e137a):
- ``BloFinDemoEventStore.record_closed_position_outcome`` appends only an
  ``OUTCOME_RECORDED`` execution event; there is no ``POSITION_CLOSED``
  event, so "position closed" and "learning outcome recorded" cannot be
  told apart after a crash between the two.
- If ``LearningExperienceMemory.record_outcome`` raises inside that
  method, the exception propagates with no durable failure/alert record,
  so a swallowed caller error silently loses the final label.
- ``alpha_learning.record_alpha_outcome`` uses event id
  ``"<experience>:final-outcome"`` while the executor uses
  ``"<experience>-outcome"``; whichever runs second hits the memory's
  "final outcome can be recorded only once" state error.  The adapter
  below standardises on the executor's ``"-outcome"`` id.
- PnL evidence there labels the same net number as both
  "before trading fees" and "after reported trading fees".  Here the
  decomposition is explicit:  net = gross - trading_fees + funding
  (funding is a signed cash flow: positive = received, negative = paid;
  trading_fees is a non-negative cost).  An exchange ``realizedPnl``
  that already includes fees/funding is *compared* against that net,
  never deducted a second time.

Ordering / crash semantics of :meth:`CloseOutcomeService.record_position_closed`:
1. Validate identity + PnL; compare against exchange net if supplied.
   A mismatch records an alert and records *no* outcome.
2. Append the ``POSITION_CLOSED`` event (idempotent, duplicate-suppressed).
3. Record the final learning outcome through the injected recorder.
4. If (3) raises, write an idempotent failure-alert record and return a
   retryable failure status instead of raising / losing the close.
   A retry reuses the same idempotency key: the event is suppressed as
   a duplicate and only the outcome step is re-attempted.
"""
from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

POSITION_CLOSED = "POSITION_CLOSED"
OUTCOME_RECORDING_FAILED = "OUTCOME_RECORDING_FAILED"
PNL_MISMATCH = "PNL_MISMATCH"
DEFAULT_PNL_TOLERANCE = Decimal("0.00000001")


def _text(value: Any, field_name: str, *, required: bool = True) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise ValueError(f"{field_name} is required")
    return text


def _decimal(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field_name} must be a finite number")
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field_name} must be a finite number") from exc
    if not number.is_finite():
        raise ValueError(f"{field_name} must be a finite number")
    return number


def _canonical(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, default=str)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CloseIdentity:
    """Every ID that must stay linked for one closed position (GAP-01)."""

    experience_id: str
    signal_id: str
    client_order_id: str
    position_id: str
    instrument_id: str
    exchange_order_id: str = ""
    exit_order_id: str = ""

    def __post_init__(self) -> None:
        for name in ("experience_id", "signal_id", "client_order_id",
                     "position_id", "instrument_id"):
            object.__setattr__(self, name, _text(getattr(self, name), name))
        object.__setattr__(self, "instrument_id", self.instrument_id.upper())
        for name in ("exchange_order_id", "exit_order_id"):
            object.__setattr__(self, name, _text(getattr(self, name), name, required=False))

    @classmethod
    def from_mapping(cls, row: Mapping[str, Any]) -> "CloseIdentity":
        return cls(
            experience_id=row.get("experience_id") or row.get("learning_experience_id") or "",
            signal_id=row.get("signal_id") or "",
            client_order_id=row.get("client_order_id") or row.get("clientOrderId") or "",
            position_id=row.get("position_id") or row.get("positionId") or "",
            instrument_id=row.get("instrument_id") or row.get("instId") or "",
            exchange_order_id=row.get("exchange_order_id") or row.get("orderId") or "",
            exit_order_id=row.get("exit_order_id") or row.get("exitOrderId") or "",
        )

    def idempotency_key(self) -> str:
        """Stable across retries/history-row ordering; one close per position.

        Keyed on the identity chain, not on PnL/history, so a retry with
        the same close is suppressed while a *different* payload under the
        same key is surfaced as a conflict by the store.
        """
        basis = "|".join((POSITION_CLOSED, self.experience_id, self.signal_id,
                          self.client_order_id, self.position_id, self.instrument_id))
        return f"{POSITION_CLOSED}:{_sha256(basis)}"

    def outcome_event_id(self) -> str:
        # Executor convention at 43e137a; alpha_learning's ":final-outcome"
        # must be migrated to this or the second writer always conflicts.
        return f"{self.experience_id}-outcome"


@dataclass(frozen=True)
class PnlBreakdown:
    """net = gross - trading_fees + funding (funding signed, fees >= 0)."""

    gross_pnl: Decimal
    trading_fees: Decimal = Decimal("0")
    funding: Decimal = Decimal("0")
    currency: str = "USDT"

    def __post_init__(self) -> None:
        for name in ("gross_pnl", "trading_fees", "funding"):
            object.__setattr__(self, name, _decimal(getattr(self, name), name))
        if self.trading_fees < 0:
            raise ValueError("trading_fees is a cost and must be >= 0; "
                             "put rebates in gross_pnl/funding, not a negative fee")
        object.__setattr__(self, "currency",
                           _text(self.currency, "currency").upper())

    @property
    def net_pnl(self) -> Decimal:
        return self.gross_pnl - self.trading_fees + self.funding

    @property
    def realized_result(self) -> str:
        if self.net_pnl > DEFAULT_PNL_TOLERANCE:
            return "PROFIT"
        if self.net_pnl < -DEFAULT_PNL_TOLERANCE:
            return "LOSS"
        return "BREAKEVEN"

    def as_evidence(self) -> dict[str, str]:
        return {
            "gross_pnl": str(self.gross_pnl),
            "trading_fees": str(self.trading_fees),
            "funding": str(self.funding),
            "net_pnl": str(self.net_pnl),
            "pnl_formula": "net = gross - trading_fees + funding",
            "pnl_currency": self.currency,
            "fee_deducted_again": "False",
        }


@dataclass(frozen=True)
class PnlComparison:
    computed_net: Decimal
    exchange_net: Decimal
    difference: Decimal  # computed - exchange
    tolerance: Decimal
    matches: bool


def compare_pnl(breakdown: PnlBreakdown, exchange_net_pnl: Any,
                *, tolerance: Any = DEFAULT_PNL_TOLERANCE) -> PnlComparison:
    """Compare component net vs an exchange net that already includes
    fees+funding (BloFin ``realizedPnl``).  Never subtract fees again."""
    exchange = _decimal(exchange_net_pnl, "exchange_net_pnl")
    tol = abs(_decimal(tolerance, "tolerance"))
    diff = breakdown.net_pnl - exchange
    return PnlComparison(breakdown.net_pnl, exchange, diff, tol, abs(diff) <= tol)


class EventStore(Protocol):
    """Durable append-only store.  Production: blofin_demo_execution_events
    (event_id/idempotency_key UNIQUE, INSERT OR IGNORE) plus an alerts table
    with the same uniqueness.  Return True iff a row was inserted."""

    def append_event(self, *, event_id: str, idempotency_key: str,
                     event_type: str, payload: Mapping[str, Any]) -> bool: ...

    def record_alert(self, *, alert_key: str, alert_type: str,
                     payload: Mapping[str, Any]) -> bool: ...


# Recorder returns a mapping like LearningExperienceMemory.record_outcome:
# {"inserted": bool, ...}.  It may raise; the service turns that into an alert.
OutcomeRecorder = Callable[..., Mapping[str, Any]]


class InMemoryCloseStore:
    """Thread-safe reference store for tests / dry runs.  Same key + same
    payload -> duplicate suppressed; same key + different payload -> conflict."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.events: dict[str, dict[str, Any]] = {}
        self.alerts: dict[str, dict[str, Any]] = {}

    def append_event(self, *, event_id: str, idempotency_key: str,
                     event_type: str, payload: Mapping[str, Any]) -> bool:
        return self._put(self.events, idempotency_key,
                         {"event_id": event_id, "event_type": event_type,
                          "payload": dict(payload)})

    def record_alert(self, *, alert_key: str, alert_type: str,
                     payload: Mapping[str, Any]) -> bool:
        return self._put(self.alerts, alert_key,
                         {"alert_type": alert_type, "payload": dict(payload)})

    def _put(self, table: dict[str, dict[str, Any]], key: str,
             record: dict[str, Any]) -> bool:
        with self._lock:
            existing = table.get(key)
            if existing is not None:
                if _canonical(existing) != _canonical(record):
                    raise IdempotencyConflict(
                        f"idempotency key {key!r} reused with different content")
                return False
            table[key] = record
            return True


class IdempotencyConflict(ValueError):
    """Same idempotency key, different immutable content."""


@dataclass
class CloseResult:
    status: str  # RECORDED | ALREADY_RECORDED | OUTCOME_RECORDING_FAILED | PNL_MISMATCH
    idempotency_key: str
    event_id: str
    outcome_event_id: str
    net_pnl: str
    realized_result: str
    position_closed_inserted: bool = False
    outcome_inserted: bool = False
    alert_inserted: bool = False
    retryable: bool = False
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class CloseOutcomeService:
    def __init__(self, store: EventStore, record_outcome: OutcomeRecorder) -> None:
        self._store = store
        self._record_outcome = record_outcome

    def record_position_closed(
        self, *, identity: CloseIdentity, pnl: PnlBreakdown,
        exit_reason: str = "UNKNOWN", history_ids: Sequence[str] = (),
        closed_at_utc: str = "", exchange_net_pnl: Any = None,
        pnl_tolerance: Any = DEFAULT_PNL_TOLERANCE,
    ) -> CloseResult:
        key = identity.idempotency_key()
        event_id = _sha256(key)
        base = dict(idempotency_key=key, event_id=event_id,
                    outcome_event_id=identity.outcome_event_id(),
                    net_pnl=str(pnl.net_pnl), realized_result=pnl.realized_result)
        history = sorted({_text(h, "history_id") for h in history_ids if str(h or "").strip()})

        if exchange_net_pnl is not None:
            cmp_ = compare_pnl(pnl, exchange_net_pnl, tolerance=pnl_tolerance)
            if not cmp_.matches:
                alert_payload = {
                    **asdict(identity), **pnl.as_evidence(),
                    "exchange_net_pnl": str(cmp_.exchange_net),
                    "difference": str(cmp_.difference),
                    "tolerance": str(cmp_.tolerance),
                    "history_ids": history, "action_required": True,
                }
                inserted = self._store.record_alert(
                    alert_key=f"{PNL_MISMATCH}:{key}", alert_type=PNL_MISMATCH,
                    payload=alert_payload)
                return CloseResult(status=PNL_MISMATCH, alert_inserted=inserted,
                                   retryable=False, detail=alert_payload, **base)

        # Immutable event payload excludes volatile/enrichable fields
        # (closed_at_utc, exit_reason wording) so a benign retry that
        # re-derives them is duplicate-suppressed, not a conflict.  The
        # store's own occurred_at column carries the timestamp.
        reason = _text(exit_reason, "exit_reason", required=False) or "UNKNOWN"
        payload = {
            **asdict(identity), **pnl.as_evidence(),
            "history_ids": history,
            "realized_result": pnl.realized_result,
            "outcome_event_id": identity.outcome_event_id(),
            "outcome_recorded": False,  # the event asserts closure, not the label
        }
        try:
            event_inserted = self._store.append_event(
                event_id=event_id, idempotency_key=key,
                event_type=POSITION_CLOSED, payload=payload)
        except IdempotencyConflict as exc:
            inserted = self._store.record_alert(
                alert_key=f"IDEMPOTENCY_CONFLICT:{key}",
                alert_type="IDEMPOTENCY_CONFLICT",
                payload={**asdict(identity), "error": str(exc),
                         "action_required": True})
            return CloseResult(status="IDEMPOTENCY_CONFLICT",
                               alert_inserted=inserted, retryable=False,
                               detail={"error": str(exc)}, **base)

        evidence = {
            "source": "BLOFIN_DEMO_POSITION_CLOSED",
            **asdict(identity), **pnl.as_evidence(),
            "exit_reason": reason, "history_ids": history,
            "closed_at_utc": closed_at_utc,
            "position_closed_idempotency_key": key,
            "mark_to_market_pnl_used": False,
        }
        try:
            saved = self._record_outcome(
                experience_id=identity.experience_id,
                event_id=identity.outcome_event_id(),
                decision_correctness="UNKNOWN",
                realized_result=pnl.realized_result,
                realized_net_pnl=float(pnl.net_pnl),
                pnl_currency=pnl.currency, final=True, evidence=evidence)
        except Exception as exc:  # durable alert, retryable; never lose the close
            alert_payload = {
                **asdict(identity), **pnl.as_evidence(), "history_ids": history,
                "outcome_event_id": identity.outcome_event_id(),
                "error_type": type(exc).__name__, "error": str(exc)[:500],
                "action_required": True, "retryable": True,
            }
            inserted = self._store.record_alert(
                alert_key=f"{OUTCOME_RECORDING_FAILED}:{key}:{type(exc).__name__}",
                alert_type=OUTCOME_RECORDING_FAILED, payload=alert_payload)
            return CloseResult(status=OUTCOME_RECORDING_FAILED,
                               position_closed_inserted=event_inserted,
                               alert_inserted=inserted, retryable=True,
                               detail=alert_payload, **base)

        outcome_inserted = bool(saved.get("inserted")) if isinstance(saved, Mapping) else False
        return CloseResult(
            status="RECORDED" if outcome_inserted else "ALREADY_RECORDED",
            position_closed_inserted=event_inserted,
            outcome_inserted=outcome_inserted, retryable=False,
            detail={"history_ids": history}, **base)


def learning_memory_outcome_recorder(memory: Any) -> OutcomeRecorder:
    """Adapt LearningExperienceMemory (duck-typed) to OutcomeRecorder.

    Integration: ``CloseOutcomeService(store, learning_memory_outcome_recorder(
    event_store.learning_memory))`` inside the same DB transaction/lock the
    executor already uses, replacing the direct ``record_outcome`` call in
    ``record_closed_position_outcome`` and the divergent alpha path.
    """
    def _record(**kwargs: Any) -> Mapping[str, Any]:
        return memory.record_outcome(**kwargs)
    return _record
