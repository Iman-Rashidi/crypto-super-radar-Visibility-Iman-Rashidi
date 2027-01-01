"""Autonomy: robot intelligence lives inside the robot.

Colleagues (همکار) are advisory/enrichment, not a single point of failure.
Modes:
- FULL: >=2 colleagues available; normal gates.
- DEGRADED: exactly 1 colleague; normal gates (one approving colleague
  suffices when deterministic gates pass, per Iman's rule).
- AUTONOMOUS: zero colleagues. Robot still scans, scores, learns and
  always manages protective exits. A NEW demo entry is allowed ONLY if
  deterministic gates + promoted internal deep model + data-quality
  checks all pass and risk limits are intact; otherwise NO_TRADE with a
  recorded reason. This revises the earlier zero-colleague=no-entry rule
  only under those strict conditions. Demo/paper/testnet only, TP/SL
  mandatory, daily loss cap and kill switch always apply.
"""
from __future__ import annotations

from typing import Any

from .math_logic import entry_allowed, protective_exit_allowed, safe_hold


def operating_mode(colleagues_available: int) -> str:
    if colleagues_available >= 2:
        return "FULL"
    if colleagues_available == 1:
        return "DEGRADED"
    return "AUTONOMOUS"


def autonomous_decision(*, colleagues_available: int, kill_switch: bool,
                        score: float, regime_ok: bool, risk_pct: float,
                        daily_loss_pct: float, leverage: float,
                        same_direction: int, net_rr: float,
                        tp_sl_present: bool, data_fresh: bool,
                        data_quality_ok: bool, blocking_veto: bool,
                        data_error: bool, ambiguous_state: bool,
                        stale_lock_unresolved: bool,
                        internal_model_promoted: bool,
                        internal_model_probability: float | None,
                        internal_model_threshold: float = 0.60) -> dict[str, Any]:
    mode = operating_mode(colleagues_available)
    hold = safe_hold(data_error=data_error, ambiguous_state=ambiguous_state,
                     stale_lock_unresolved=stale_lock_unresolved)
    base = dict(score=score, regime_ok=regime_ok, risk_pct=risk_pct,
                daily_loss_pct=daily_loss_pct, leverage=leverage,
                same_direction=same_direction, net_rr=net_rr,
                tp_sl_present=tp_sl_present, data_fresh=data_fresh,
                blocking_veto=blocking_veto, hold=hold)
    # Scanning/learning/protective exits never depend on colleagues.
    always = {"scan": True, "learn": True,
              "protective_exit": protective_exit_allowed()}
    if kill_switch:
        return {"mode": mode, **always, "entry": False,
                "reason": "KILL_SWITCH"}
    if mode in ("FULL", "DEGRADED"):
        allowed = entry_allowed(colleagues_available=colleagues_available, **base)
        return {"mode": mode, **always, "entry": allowed,
                "reason": "GATES_PASS" if allowed else "GATES_FAIL"}
    # AUTONOMOUS: strict internal-intelligence gate.
    deterministic = entry_allowed(colleagues_available=1, **base)  # colleague term neutralised
    model_ok = bool(internal_model_promoted
                    and internal_model_probability is not None
                    and internal_model_probability >= internal_model_threshold)
    allowed = bool(deterministic and data_quality_ok and model_ok)
    if allowed:
        reason = "AUTONOMOUS_GATES_AND_PROMOTED_MODEL_PASS"
    elif not internal_model_promoted:
        reason = "NO_TRADE_INTERNAL_MODEL_NOT_PROMOTED"
    elif not data_quality_ok:
        reason = "NO_TRADE_DATA_QUALITY"
    elif not model_ok:
        reason = "NO_TRADE_INTERNAL_MODEL_PROBABILITY"
    else:
        reason = "NO_TRADE_DETERMINISTIC_GATES"
    return {"mode": mode, **always, "entry": allowed, "reason": reason}
