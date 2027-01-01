"""GAP-03 repair: independent escalation for unverified exchange protection.

Pure policy module -- no I/O, no network, no order submission.  It only
classifies protection evidence and decides whether a critical alert and an
approved protective action are due.  The caller (position manager) performs
the actual audit record + close through its existing, already-guarded path.

Why this exists (FINAL-AUDIT-GAP-REPORT-FA.md, GAP-03 / CRITICAL):
    302 position-manager evaluations were all
    NOT_VERIFIED_NO_EXACT_POSITION_LINK with zero matched protective orders,
    all HOLD, heartbeat ALIVE, zero critical alerts.  On staging
    (43e137a) ``crypto_super_radar/web_app.py``
    ``_blofin_demo_position_manager_cycle`` only activates Risk Override
    when the mark price has *already crossed* the stored stop-loss
    threshold AND no exchange SL can be verified.  NOT_VERIFIED alone is
    neither a stop nor an escalation condition, so an unprotected position
    can sit indefinitely as long as price stays above the stop.

Policy implemented here:
    1. Protection state is an INDEPENDENT risk state.  It is not derived
       from, and cannot be cleared by, the HOLD/EXIT decision, market
       evidence, or heartbeat.  ``heartbeat_status`` is accepted only so
       callers can pass it through; it is explicitly ignored.
    2. Protection is CONFIRMED only by exact-link evidence: a protective
       order matched by EXACT_POSITION_ID or EXACT_CLIENT_ORDER_ID (the
       only ``matched_by`` values ``_blofin_demo_protective_order_evidence``
       emits) carrying a positive, finite SL trigger price.  A missing
       link is NEVER confirmed protection -- a bare status string claiming
       "BOTH_TP_AND_SL_VISIBLE" without the exact link and SL price is
       treated as unverified.
    3. The stop-loss is the protective leg.  TP-only evidence therefore
       means the downside is unprotected and escalates like NOT_VERIFIED.
       SL-only evidence confirms downside protection (staging treats TP as
       manager-handled: ``post_fill_sl_verified`` / ``tp_required=False``)
       and raises no alert, unless ``require_tp=True`` is configured.
    4. Unverified protection gets a bounded ambiguity window
       (``ambiguity_window_seconds``, default 120s) to absorb transient
       read/link lag.  Inside the window: WARNING, monitor, no protective
       action.  At/after the window: CRITICAL alert plus the approved
       protective action ``RISK_OVERRIDE_EXIT_AUTHORIZED`` with a
       protective close request for the caller to execute.
    5. READ_FAILED / INVALID_RESPONSE / unknown statuses are "unknown",
       never "confirmed" and never "verified absent".  They share the same
       ambiguity window and escalate the same way if they persist --
       persistent inability to verify protection is itself the risk.
    6. If the stop-loss threshold is already crossed AND the SL is
       verified absent (NOT_VERIFIED / TP-only / matched-without-prices),
       escalation is immediate (window bypassed), preserving staging's
       existing Risk Override behaviour.  READ_FAILED at the threshold
       does not bypass: unknown is not absent.
    7. The window is continuous per position: switching unverified
       sub-status (NOT_VERIFIED -> READ_FAILED -> TP-only) does not reset
       it.  Only confirmed protection (or forgetting the position, e.g.
       it closed) resets the episode.  State is serialisable
       (``snapshot``/``restore``) so a process restart does not silently
       restart the ambiguity window.

Integration point (staging web_app.py, do not modify here):
    In ``_blofin_demo_position_manager_cycle`` (line 13428), right after
    ``protective_evidence = _blofin_demo_protective_order_evidence(...)``
    (line 13659) and before the ``if not reason:`` HOLD branch (line
    13829), evaluate this tracker with the evidence, the position id and
    ``stop_loss_threshold_reached``.  On
    ``decision.protective_action_authorized`` record the existing
    ``RISK_OVERRIDE_EXIT_AUTHORIZED`` audit event (line 13843 pattern) and
    call the existing ``_blofin_manual_close_position(...,
    action_source="RISK_OVERRIDE", ...)`` (line 13859 pattern), then
    ``continue`` -- regardless of ``reason``/HOLD and heartbeat.  Persist
    ``tracker.snapshot()`` alongside the manager state and ``restore()``
    it on startup.  ``decision.escalation_newly_triggered`` lets the
    caller emit the critical alert once per episode while
    ``critical_alert``/``protective_action_authorized`` stay true on
    every later cycle until protection is confirmed or the position is
    gone (caller-side close reconciliation already prevents duplicates).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Optional, Union

__all__ = [
    "DEFAULT_AMBIGUITY_WINDOW_SECONDS",
    "EXACT_LINK_MATCHES",
    "PROTECTIVE_ACTION",
    "AlertLevel",
    "ProtectionClassification",
    "ProtectionDecision",
    "ProtectionEscalationTracker",
    "RiskState",
    "classify_protection",
]

DEFAULT_AMBIGUITY_WINDOW_SECONDS = 120.0

#: The only match bases that can ever confirm protection.  These are the
#: exact values emitted by ``_blofin_demo_protective_order_evidence``.
EXACT_LINK_MATCHES = frozenset({"EXACT_POSITION_ID", "EXACT_CLIENT_ORDER_ID"})

#: Approved protective action authorised after the ambiguity window.  This
#: is the audit event name staging already uses for its Risk Override exit.
PROTECTIVE_ACTION = "RISK_OVERRIDE_EXIT_AUTHORIZED"

# Statuses where an exact-linked read succeeded and no usable SL exists:
# the SL is *verified absent*, not merely unknown.
_VERIFIED_SL_ABSENT_STATUSES = frozenset({
    "NOT_VERIFIED_NO_EXACT_POSITION_LINK",
    "TP_ONLY_VISIBLE",
    "MATCHED_ORDER_WITHOUT_VALID_TP_SL_PRICES",
})

# Statuses claiming visible protection; still require exact link + prices.
_CLAIMED_VISIBLE_STATUSES = frozenset({
    "BOTH_TP_AND_SL_VISIBLE",
    "SL_ONLY_VISIBLE",
    "TP_ONLY_VISIBLE",
})


class RiskState(str, Enum):
    """Independent protection risk state (not HOLD/EXIT, not heartbeat)."""

    PROTECTION_VERIFIED = "PROTECTION_VERIFIED"
    PROTECTION_AMBIGUOUS = "PROTECTION_AMBIGUOUS"  # unverified, in window
    PROTECTION_UNVERIFIED_CRITICAL = "PROTECTION_UNVERIFIED_CRITICAL"


class AlertLevel(str, Enum):
    NONE = "NONE"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


@dataclass(frozen=True)
class ProtectionClassification:
    """What one piece of protection evidence actually proves."""

    status: str  # normalised evidence status, "MISSING_EVIDENCE" if none
    protection_confirmed: bool
    sl_verified: bool
    tp_verified: bool
    exact_link: bool
    sl_verified_absent: bool  # read succeeded, no usable SL (not "unknown")
    reason_code: str


@dataclass(frozen=True)
class ProtectionDecision:
    """Escalation decision for one position at one instant. Pure data."""

    position_key: str
    risk_state: RiskState
    alert_level: AlertLevel
    critical_alert: bool
    protective_action_authorized: bool
    protective_action: Optional[str]  # PROTECTIVE_ACTION or None
    protective_close_requested: bool
    escalation_newly_triggered: bool  # first critical cycle of the episode
    protection_confirmed: bool
    protection_status: str
    reason_code: str
    first_unverified_at: Optional[float]  # epoch seconds
    unverified_for_seconds: float
    ambiguity_window_seconds: float
    heartbeat_ignored: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "position_key": self.position_key,
            "risk_state": self.risk_state.value,
            "alert_level": self.alert_level.value,
            "critical_alert": self.critical_alert,
            "protective_action_authorized": self.protective_action_authorized,
            "protective_action": self.protective_action,
            "protective_close_requested": self.protective_close_requested,
            "escalation_newly_triggered": self.escalation_newly_triggered,
            "protection_confirmed": self.protection_confirmed,
            "protection_status": self.protection_status,
            "reason_code": self.reason_code,
            "first_unverified_at": self.first_unverified_at,
            "unverified_for_seconds": self.unverified_for_seconds,
            "ambiguity_window_seconds": self.ambiguity_window_seconds,
            "heartbeat_ignored": self.heartbeat_ignored,
        }


def _positive_finite(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(number) and number > 0


def _exact_link(evidence: Mapping[str, Any]) -> bool:
    matched_by = evidence.get("matched_by")
    if isinstance(matched_by, str):
        return matched_by.strip().upper() in EXACT_LINK_MATCHES
    if isinstance(matched_by, (list, tuple, set, frozenset)):
        return any(
            isinstance(item, str) and item.strip().upper() in EXACT_LINK_MATCHES
            for item in matched_by
        )
    return False


def classify_protection(
    evidence: Union[Mapping[str, Any], str, None],
    *,
    require_tp: bool = False,
) -> ProtectionClassification:
    """Classify protection evidence; a missing link is never confirmed.

    ``evidence`` is the dict returned by staging's
    ``_blofin_demo_protective_order_evidence`` (``status``, ``matched_by``,
    ``orders`` with ``sl_trigger_price``/``tp_trigger_price``).  A bare
    status string or ``None`` carries no exact link, so it can never
    confirm protection.
    """
    if not isinstance(evidence, Mapping):
        status = (
            str(evidence).strip().upper()
            if isinstance(evidence, str) and evidence.strip()
            else "MISSING_EVIDENCE"
        )
        return ProtectionClassification(
            status=status,
            protection_confirmed=False,
            sl_verified=False,
            tp_verified=False,
            exact_link=False,
            # A bare claim proves neither presence nor absence.
            sl_verified_absent=False,
            reason_code="MISSING_EXACT_LINK_NEVER_CONFIRMED",
        )

    status = str(evidence.get("status") or "").strip().upper() or "MISSING_EVIDENCE"
    exact_link = _exact_link(evidence)
    orders = evidence.get("orders")
    orders = orders if isinstance(orders, (list, tuple)) else []
    order_rows = [row for row in orders if isinstance(row, Mapping)]

    def _has_price(*keys: str) -> bool:
        return any(
            _positive_finite(row.get(key)) for row in order_rows for key in keys
        )

    sl_price_visible = _has_price("sl_trigger_price", "slTriggerPrice")
    tp_price_visible = _has_price("tp_trigger_price", "tpTriggerPrice")

    # Confirmation needs all three: a status claiming SL visibility, the
    # exact position/client-order link, and a real SL trigger price on a
    # matched order.  Anything less is unverified.
    sl_verified = bool(
        exact_link
        and sl_price_visible
        and status in {"BOTH_TP_AND_SL_VISIBLE", "SL_ONLY_VISIBLE"}
    )
    tp_verified = bool(
        exact_link
        and tp_price_visible
        and status in {"BOTH_TP_AND_SL_VISIBLE", "TP_ONLY_VISIBLE"}
    )
    protection_confirmed = sl_verified and (tp_verified or not require_tp)

    if protection_confirmed:
        reason_code = (
            "EXACT_LINKED_SL_AND_TP_VERIFIED"
            if tp_verified
            else "EXACT_LINKED_SL_VERIFIED_TP_NOT_REQUIRED"
        )
    elif status in _CLAIMED_VISIBLE_STATUSES and not exact_link:
        reason_code = "MISSING_EXACT_LINK_NEVER_CONFIRMED"
    elif status in _CLAIMED_VISIBLE_STATUSES and not sl_price_visible:
        reason_code = "CLAIMED_PROTECTION_WITHOUT_VALID_SL_PRICE"
    elif status == "TP_ONLY_VISIBLE":
        reason_code = "TP_ONLY_DOWNSIDE_UNPROTECTED"
    elif status == "SL_ONLY_VISIBLE" and require_tp:
        reason_code = "SL_VERIFIED_BUT_TP_REQUIRED_AND_UNVERIFIED"
    elif status == "NOT_VERIFIED_NO_EXACT_POSITION_LINK":
        reason_code = "NO_EXACT_POSITION_LINK"
    elif status in {"READ_FAILED", "INVALID_RESPONSE"}:
        reason_code = "PROTECTION_READ_FAILED_UNKNOWN"
    elif status == "MATCHED_ORDER_WITHOUT_VALID_TP_SL_PRICES":
        reason_code = "MATCHED_ORDER_WITHOUT_VALID_SL_PRICE"
    else:
        reason_code = "PROTECTION_STATE_UNKNOWN"

    return ProtectionClassification(
        status=status,
        protection_confirmed=protection_confirmed,
        sl_verified=sl_verified,
        tp_verified=tp_verified,
        exact_link=exact_link,
        sl_verified_absent=status in _VERIFIED_SL_ABSENT_STATUSES,
        reason_code=reason_code,
    )


@dataclass
class _Episode:
    first_unverified_at: float
    escalated: bool = False


@dataclass
class ProtectionEscalationTracker:
    """Per-position ambiguity-window tracker. Pure and deterministic.

    Time is injected (``now`` as epoch seconds or an aware ``datetime``)
    so behaviour is fully testable and independent of wall-clock reads.
    """

    ambiguity_window_seconds: float = DEFAULT_AMBIGUITY_WINDOW_SECONDS
    require_tp: bool = False
    _episodes: dict[str, _Episode] = field(default_factory=dict)

    def __post_init__(self) -> None:
        window = float(self.ambiguity_window_seconds)
        if not math.isfinite(window) or window < 0:
            raise ValueError(
                "ambiguity_window_seconds must be a finite number >= 0"
            )
        self.ambiguity_window_seconds = window

    # -- state persistence (restart must not reset the window) ----------
    def snapshot(self) -> dict[str, Any]:
        return {
            "ambiguity_window_seconds": self.ambiguity_window_seconds,
            "require_tp": self.require_tp,
            "episodes": {
                key: {
                    "first_unverified_at": episode.first_unverified_at,
                    "escalated": episode.escalated,
                }
                for key, episode in self._episodes.items()
            },
        }

    @classmethod
    def restore(cls, snapshot: Mapping[str, Any]) -> "ProtectionEscalationTracker":
        tracker = cls(
            ambiguity_window_seconds=float(
                snapshot.get(
                    "ambiguity_window_seconds", DEFAULT_AMBIGUITY_WINDOW_SECONDS
                )
            ),
            require_tp=bool(snapshot.get("require_tp", False)),
        )
        episodes = snapshot.get("episodes")
        if isinstance(episodes, Mapping):
            for key, raw in episodes.items():
                if not isinstance(raw, Mapping):
                    continue
                try:
                    first = float(raw["first_unverified_at"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(first):
                    tracker._episodes[str(key)] = _Episode(
                        first_unverified_at=first,
                        escalated=bool(raw.get("escalated", False)),
                    )
        return tracker

    def forget(self, position_key: str) -> None:
        """Drop an episode, e.g. the position closed or was reconciled."""
        self._episodes.pop(str(position_key), None)

    # -- core policy ------------------------------------------------------
    def evaluate(
        self,
        position_key: str,
        evidence: Union[Mapping[str, Any], str, None],
        *,
        now: Union[float, int, datetime],
        stop_loss_threshold_reached: bool = False,
        heartbeat_status: Any = None,  # accepted and deliberately ignored
    ) -> ProtectionDecision:
        """Decide the protection risk state for one position.

        ``heartbeat_status`` never influences the outcome: an ALIVE
        heartbeat does not clear unverified protection, and a dead
        heartbeat does not create an alert for verified protection.
        """
        del heartbeat_status  # GAP-03: heartbeat is irrelevant here.
        key = str(position_key or "").strip()
        if not key:
            raise ValueError("position_key must be a non-empty identifier")
        now_epoch = _to_epoch(now)
        classification = classify_protection(evidence, require_tp=self.require_tp)

        if classification.protection_confirmed:
            # Confirmed protection ends any episode; no alert, ever, and
            # a later unverified spell starts a fresh ambiguity window.
            self._episodes.pop(key, None)
            return ProtectionDecision(
                position_key=key,
                risk_state=RiskState.PROTECTION_VERIFIED,
                alert_level=AlertLevel.NONE,
                critical_alert=False,
                protective_action_authorized=False,
                protective_action=None,
                protective_close_requested=False,
                escalation_newly_triggered=False,
                protection_confirmed=True,
                protection_status=classification.status,
                reason_code=classification.reason_code,
                first_unverified_at=None,
                unverified_for_seconds=0.0,
                ambiguity_window_seconds=self.ambiguity_window_seconds,
            )

        episode = self._episodes.get(key)
        if episode is None:
            episode = _Episode(first_unverified_at=now_epoch)
            self._episodes[key] = episode
        # Continuous unverified spell: sub-status changes never reset the
        # window; a backwards clock never manufactures elapsed time.
        unverified_for = max(0.0, now_epoch - episode.first_unverified_at)

        immediate = bool(
            stop_loss_threshold_reached and classification.sl_verified_absent
        )
        window_expired = unverified_for >= self.ambiguity_window_seconds

        if immediate or window_expired:
            newly = not episode.escalated
            episode.escalated = True
            return ProtectionDecision(
                position_key=key,
                risk_state=RiskState.PROTECTION_UNVERIFIED_CRITICAL,
                alert_level=AlertLevel.CRITICAL,
                critical_alert=True,
                protective_action_authorized=True,
                protective_action=PROTECTIVE_ACTION,
                protective_close_requested=True,
                escalation_newly_triggered=newly,
                protection_confirmed=False,
                protection_status=classification.status,
                reason_code=(
                    "STOP_LOSS_CROSSED_WITHOUT_VERIFIED_SL"
                    if immediate and not window_expired
                    else "UNVERIFIED_PROTECTION_AMBIGUITY_WINDOW_EXPIRED:"
                    + classification.reason_code
                ),
                first_unverified_at=episode.first_unverified_at,
                unverified_for_seconds=unverified_for,
                ambiguity_window_seconds=self.ambiguity_window_seconds,
            )

        return ProtectionDecision(
            position_key=key,
            risk_state=RiskState.PROTECTION_AMBIGUOUS,
            alert_level=AlertLevel.WARNING,
            critical_alert=False,
            protective_action_authorized=False,
            protective_action=None,
            protective_close_requested=False,
            escalation_newly_triggered=False,
            protection_confirmed=False,
            protection_status=classification.status,
            reason_code=(
                "UNVERIFIED_PROTECTION_WITHIN_AMBIGUITY_WINDOW:"
                + classification.reason_code
            ),
            first_unverified_at=episode.first_unverified_at,
            unverified_for_seconds=unverified_for,
            ambiguity_window_seconds=self.ambiguity_window_seconds,
        )


def _to_epoch(now: Union[float, int, datetime]) -> float:
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.timestamp()
    epoch = float(now)
    if not math.isfinite(epoch):
        raise ValueError("now must be finite epoch seconds or a datetime")
    return epoch
