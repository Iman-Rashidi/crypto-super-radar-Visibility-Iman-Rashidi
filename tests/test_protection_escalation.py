"""GAP-03 tests: unverified exchange protection must escalate on its own.

Run from anywhere:
    python3 -m unittest discover -s ~/workspace/crypto-gap-repair-2027-01-01/gap03 -v
    python3 ~/workspace/crypto-gap-repair-2027-01-01/gap03/test_protection_escalation.py
"""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from crypto_super_radar.protection_escalation import (  # noqa: E402
    AlertLevel,
    ProtectionEscalationTracker,
    RiskState,
    classify_protection,
)

T0 = 1_767_225_600.0  # fixed epoch; time is injected, never wall-clock
POS = "ETH-USDT:position-1"


def evidence(status, matched_by=None, orders=None):
    """Shape mirrors staging _blofin_demo_protective_order_evidence output."""
    return {
        "status": status,
        "source": "BLOFIN_PENDING_TPSL",
        "matched_by": matched_by,
        "orders": orders if orders is not None else [],
    }


def verified_both():
    return evidence(
        "BOTH_TP_AND_SL_VISIBLE",
        matched_by=["EXACT_POSITION_ID"],
        orders=[{
            "matched_by": "EXACT_POSITION_ID",
            "tpsl_id": "tpsl-1",
            "tp_trigger_price": "2100",
            "sl_trigger_price": "1900",
        }],
    )


def sl_only():
    return evidence(
        "SL_ONLY_VISIBLE",
        matched_by=["EXACT_CLIENT_ORDER_ID"],
        orders=[{
            "matched_by": "EXACT_CLIENT_ORDER_ID",
            "tpsl_id": "tpsl-2",
            "tp_trigger_price": None,
            "sl_trigger_price": "1900",
        }],
    )


def tp_only():
    return evidence(
        "TP_ONLY_VISIBLE",
        matched_by=["EXACT_POSITION_ID"],
        orders=[{
            "matched_by": "EXACT_POSITION_ID",
            "tpsl_id": "tpsl-3",
            "tp_trigger_price": "2100",
            "sl_trigger_price": None,
        }],
    )


def not_verified():
    return evidence("NOT_VERIFIED_NO_EXACT_POSITION_LINK")


def read_failed():
    return evidence("READ_FAILED")


class VerifiedProtectionTests(unittest.TestCase):
    def test_verified_both_no_alert_even_after_long_time_and_dead_heartbeat(self):
        tracker = ProtectionEscalationTracker()
        for offset in (0, 120, 86_400):
            decision = tracker.evaluate(
                POS, verified_both(), now=T0 + offset,
                heartbeat_status="DEAD",
            )
            self.assertEqual(decision.risk_state, RiskState.PROTECTION_VERIFIED)
            self.assertEqual(decision.alert_level, AlertLevel.NONE)
            self.assertFalse(decision.critical_alert)
            self.assertFalse(decision.protective_action_authorized)
            self.assertFalse(decision.protective_close_requested)
            self.assertIsNone(decision.protective_action)
            self.assertTrue(decision.protection_confirmed)

    def test_no_false_alert_verified_clears_episode_and_restarts_window(self):
        tracker = ProtectionEscalationTracker(ambiguity_window_seconds=120)
        tracker.evaluate(POS, not_verified(), now=T0)
        cleared = tracker.evaluate(POS, verified_both(), now=T0 + 60)
        self.assertFalse(cleared.critical_alert)
        # A new unverified spell gets a fresh window, not the old one.
        again = tracker.evaluate(POS, not_verified(), now=T0 + 1_000)
        self.assertEqual(again.risk_state, RiskState.PROTECTION_AMBIGUOUS)
        self.assertFalse(again.critical_alert)
        self.assertEqual(again.first_unverified_at, T0 + 1_000)

    def test_sl_only_is_confirmed_downside_protection_no_alert(self):
        tracker = ProtectionEscalationTracker()
        decision = tracker.evaluate(
            POS, sl_only(), now=T0 + 86_400, heartbeat_status="ALIVE",
        )
        self.assertTrue(decision.protection_confirmed)
        self.assertEqual(decision.alert_level, AlertLevel.NONE)
        self.assertFalse(decision.critical_alert)
        classification = classify_protection(sl_only())
        self.assertTrue(classification.sl_verified)
        self.assertFalse(classification.tp_verified)

    def test_sl_only_escalates_only_when_tp_explicitly_required(self):
        tracker = ProtectionEscalationTracker(require_tp=True)
        tracker.evaluate(POS, sl_only(), now=T0)
        decision = tracker.evaluate(POS, sl_only(), now=T0 + 120)
        self.assertTrue(decision.critical_alert)
        self.assertTrue(decision.protective_action_authorized)


class NotVerifiedEscalationTests(unittest.TestCase):
    def test_not_verified_within_window_warns_without_protective_action(self):
        tracker = ProtectionEscalationTracker()  # default window 120s
        self.assertEqual(tracker.ambiguity_window_seconds, 120.0)
        first = tracker.evaluate(POS, not_verified(), now=T0,
                                 heartbeat_status="ALIVE")
        self.assertEqual(first.risk_state, RiskState.PROTECTION_AMBIGUOUS)
        self.assertEqual(first.alert_level, AlertLevel.WARNING)
        self.assertFalse(first.critical_alert)
        self.assertFalse(first.protective_action_authorized)
        just_inside = tracker.evaluate(POS, not_verified(), now=T0 + 119.9,
                                       heartbeat_status="ALIVE")
        self.assertFalse(just_inside.critical_alert)
        self.assertFalse(just_inside.protective_close_requested)

    def test_not_verified_after_window_critical_plus_approved_action(self):
        # The GAP-03 scenario: HOLD + heartbeat ALIVE must not suppress it.
        tracker = ProtectionEscalationTracker()
        tracker.evaluate(POS, not_verified(), now=T0, heartbeat_status="ALIVE")
        decision = tracker.evaluate(POS, not_verified(), now=T0 + 120,
                                    heartbeat_status="ALIVE")
        self.assertEqual(
            decision.risk_state, RiskState.PROTECTION_UNVERIFIED_CRITICAL)
        self.assertEqual(decision.alert_level, AlertLevel.CRITICAL)
        self.assertTrue(decision.critical_alert)
        self.assertTrue(decision.protective_action_authorized)
        self.assertEqual(
            decision.protective_action, "RISK_OVERRIDE_EXIT_AUTHORIZED")
        self.assertTrue(decision.protective_close_requested)
        self.assertTrue(decision.escalation_newly_triggered)
        self.assertFalse(decision.protection_confirmed)
        self.assertEqual(decision.unverified_for_seconds, 120.0)
        # Later cycles stay critical/authorised but are not "new" alerts.
        later = tracker.evaluate(POS, not_verified(), now=T0 + 600,
                                 heartbeat_status="ALIVE")
        self.assertTrue(later.critical_alert)
        self.assertTrue(later.protective_action_authorized)
        self.assertFalse(later.escalation_newly_triggered)

    def test_window_is_configurable(self):
        tracker = ProtectionEscalationTracker(ambiguity_window_seconds=30)
        tracker.evaluate(POS, not_verified(), now=T0)
        self.assertFalse(
            tracker.evaluate(POS, not_verified(), now=T0 + 29).critical_alert)
        self.assertTrue(
            tracker.evaluate(POS, not_verified(), now=T0 + 30).critical_alert)

    def test_zero_window_escalates_immediately_and_bad_window_rejected(self):
        tracker = ProtectionEscalationTracker(ambiguity_window_seconds=0)
        self.assertTrue(
            tracker.evaluate(POS, not_verified(), now=T0).critical_alert)
        with self.assertRaises(ValueError):
            ProtectionEscalationTracker(ambiguity_window_seconds=-1)
        with self.assertRaises(ValueError):
            ProtectionEscalationTracker(
                ambiguity_window_seconds=float("inf"))

    def test_302_hold_evaluations_like_audit_would_have_escalated(self):
        # Audit: 302 evaluations, all NOT_VERIFIED, all HOLD, heartbeat
        # ALIVE, zero critical alerts.  At the manager's 15s interval the
        # window expires at evaluation 9 (t=120s); it must not reach 302.
        tracker = ProtectionEscalationTracker()
        decisions = [
            tracker.evaluate(POS, not_verified(), now=T0 + 15 * i,
                             heartbeat_status="ALIVE")
            for i in range(302)
        ]
        self.assertFalse(any(d.critical_alert for d in decisions[:8]))
        self.assertTrue(decisions[8].critical_alert)
        self.assertTrue(decisions[8].escalation_newly_triggered)
        self.assertTrue(all(d.critical_alert for d in decisions[8:]))
        self.assertEqual(
            sum(d.escalation_newly_triggered for d in decisions), 1)


class ReadFailedAndTpOnlyTests(unittest.TestCase):
    def test_read_failed_unknown_within_window_then_critical(self):
        tracker = ProtectionEscalationTracker()
        first = tracker.evaluate(POS, read_failed(), now=T0)
        self.assertEqual(first.risk_state, RiskState.PROTECTION_AMBIGUOUS)
        self.assertFalse(first.protection_confirmed)
        decision = tracker.evaluate(POS, read_failed(), now=T0 + 121)
        self.assertTrue(decision.critical_alert)
        self.assertEqual(
            decision.protective_action, "RISK_OVERRIDE_EXIT_AUTHORIZED")
        self.assertIn("PROTECTION_READ_FAILED_UNKNOWN", decision.reason_code)

    def test_tp_only_downside_unprotected_escalates_after_window(self):
        tracker = ProtectionEscalationTracker()
        classification = classify_protection(tp_only())
        self.assertTrue(classification.tp_verified)
        self.assertFalse(classification.sl_verified)
        self.assertFalse(classification.protection_confirmed)
        self.assertTrue(classification.sl_verified_absent)
        tracker.evaluate(POS, tp_only(), now=T0)
        self.assertFalse(
            tracker.evaluate(POS, tp_only(), now=T0 + 60).critical_alert)
        decision = tracker.evaluate(POS, tp_only(), now=T0 + 120)
        self.assertTrue(decision.critical_alert)
        self.assertTrue(decision.protective_close_requested)

    def test_substatus_changes_do_not_reset_window(self):
        tracker = ProtectionEscalationTracker()
        tracker.evaluate(POS, not_verified(), now=T0)
        tracker.evaluate(POS, read_failed(), now=T0 + 60)
        decision = tracker.evaluate(POS, tp_only(), now=T0 + 120)
        self.assertTrue(decision.critical_alert)
        self.assertEqual(decision.first_unverified_at, T0)


class MissingLinkNeverConfirmedTests(unittest.TestCase):
    def test_claimed_visible_without_exact_link_is_unverified(self):
        claimed = evidence(
            "BOTH_TP_AND_SL_VISIBLE",
            matched_by=None,
            orders=[{"tp_trigger_price": "2100", "sl_trigger_price": "1900"}],
        )
        classification = classify_protection(claimed)
        self.assertFalse(classification.exact_link)
        self.assertFalse(classification.protection_confirmed)
        tracker = ProtectionEscalationTracker()
        tracker.evaluate(POS, claimed, now=T0)
        self.assertTrue(
            tracker.evaluate(POS, claimed, now=T0 + 120).critical_alert)

    def test_bare_status_string_and_none_never_confirm(self):
        for bare in ("BOTH_TP_AND_SL_VISIBLE", "SL_ONLY_VISIBLE", None, ""):
            classification = classify_protection(bare)
            self.assertFalse(classification.protection_confirmed, bare)
            self.assertFalse(classification.sl_verified_absent, bare)

    def test_exact_link_without_valid_sl_price_is_unverified(self):
        for bad_price in (None, "", "0", "-5", "nan", "inf", "abc"):
            broken = evidence(
                "SL_ONLY_VISIBLE",
                matched_by=["EXACT_POSITION_ID"],
                orders=[{"sl_trigger_price": bad_price}],
            )
            self.assertFalse(
                classify_protection(broken).protection_confirmed, bad_price)

    def test_unknown_status_is_unverified_not_confirmed(self):
        weird = evidence("SOMETHING_NEW", matched_by=["EXACT_POSITION_ID"],
                         orders=[{"sl_trigger_price": "1900"}])
        self.assertFalse(classify_protection(weird).protection_confirmed)


class StopLossThresholdTests(unittest.TestCase):
    def test_sl_crossed_and_verified_absent_escalates_immediately(self):
        # Preserves staging's existing Risk Override: no waiting out the
        # ambiguity window once price is through the stop unprotected.
        for ev in (not_verified(), tp_only()):
            tracker = ProtectionEscalationTracker()
            decision = tracker.evaluate(
                POS, ev, now=T0, stop_loss_threshold_reached=True)
            self.assertTrue(decision.critical_alert)
            self.assertTrue(decision.protective_action_authorized)
            self.assertEqual(
                decision.reason_code,
                "STOP_LOSS_CROSSED_WITHOUT_VERIFIED_SL")

    def test_sl_crossed_but_read_failed_is_unknown_not_absent(self):
        tracker = ProtectionEscalationTracker()
        decision = tracker.evaluate(
            POS, read_failed(), now=T0, stop_loss_threshold_reached=True)
        self.assertFalse(decision.critical_alert)  # window still applies
        later = tracker.evaluate(
            POS, read_failed(), now=T0 + 120,
            stop_loss_threshold_reached=True)
        self.assertTrue(later.critical_alert)

    def test_sl_crossed_with_verified_sl_no_alert_from_this_policy(self):
        # Exchange SL exists; staging's await-exchange-SL path owns this.
        tracker = ProtectionEscalationTracker()
        decision = tracker.evaluate(
            POS, verified_both(), now=T0, stop_loss_threshold_reached=True)
        self.assertFalse(decision.critical_alert)
        self.assertFalse(decision.protective_action_authorized)


class TrackerStateTests(unittest.TestCase):
    def test_positions_are_independent(self):
        tracker = ProtectionEscalationTracker()
        tracker.evaluate("pos-a", not_verified(), now=T0)
        tracker.evaluate("pos-b", verified_both(), now=T0)
        self.assertTrue(tracker.evaluate(
            "pos-a", not_verified(), now=T0 + 120).critical_alert)
        self.assertFalse(tracker.evaluate(
            "pos-b", verified_both(), now=T0 + 120).critical_alert)
        # pos-b turning unverified later starts its own window.
        self.assertFalse(tracker.evaluate(
            "pos-b", not_verified(), now=T0 + 120).critical_alert)

    def test_snapshot_restore_preserves_window_across_restart(self):
        tracker = ProtectionEscalationTracker()
        tracker.evaluate(POS, not_verified(), now=T0)
        restored = ProtectionEscalationTracker.restore(tracker.snapshot())
        decision = restored.evaluate(POS, not_verified(), now=T0 + 120)
        self.assertTrue(decision.critical_alert)
        self.assertEqual(decision.first_unverified_at, T0)

    def test_forget_and_backwards_clock(self):
        tracker = ProtectionEscalationTracker()
        tracker.evaluate(POS, not_verified(), now=T0)
        backwards = tracker.evaluate(POS, not_verified(), now=T0 - 3_600)
        self.assertFalse(backwards.critical_alert)
        self.assertEqual(backwards.unverified_for_seconds, 0.0)
        tracker.forget(POS)  # e.g. position closed/reconciled
        fresh = tracker.evaluate(POS, not_verified(), now=T0 + 86_400)
        self.assertFalse(fresh.critical_alert)

    def test_datetime_now_and_decision_dict(self):
        tracker = ProtectionEscalationTracker()
        start = datetime(2027, 1, 1, tzinfo=timezone.utc)
        tracker.evaluate(POS, not_verified(), now=start)
        decision = tracker.evaluate(
            POS, not_verified(), now=start + timedelta(seconds=120))
        self.assertTrue(decision.critical_alert)
        payload = decision.to_dict()
        self.assertEqual(payload["risk_state"],
                         "PROTECTION_UNVERIFIED_CRITICAL")
        self.assertEqual(payload["protective_action"],
                         "RISK_OVERRIDE_EXIT_AUTHORIZED")
        self.assertTrue(payload["heartbeat_ignored"])

    def test_empty_position_key_rejected(self):
        tracker = ProtectionEscalationTracker()
        with self.assertRaises(ValueError):
            tracker.evaluate("  ", not_verified(), now=T0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
