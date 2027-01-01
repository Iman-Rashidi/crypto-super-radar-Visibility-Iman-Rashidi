"""Simulated entry/exit tests for GAP-02 + GAP-01. No exchange, no orders.

Run: python3 -m pytest gap0201/test_gap0201.py -q
 or: python3 -m unittest gap0201.test_gap0201 -v   (from parent dir)
"""
from __future__ import annotations

import unittest
from decimal import Decimal

from crypto_super_radar.close_outcome import (
    POSITION_CLOSED, CloseIdentity, CloseOutcomeService, InMemoryCloseStore,
    PnlBreakdown, compare_pnl, learning_memory_outcome_recorder,
)
from crypto_super_radar.linkage_reconciliation import (
    LinkageRecord, linkage_idempotency_key, reconcile_linkages,
)

IDENTITY = CloseIdentity(
    experience_id="ch1v2-exp-1", signal_id="sig-1", client_order_id="client1",
    exchange_order_id="exch-1", position_id="pos-1", exit_order_id="exit-1",
    instrument_id="btc-usdt")
# Entry 100 -> exit 110, qty 1: gross +10, fees 0.12, funding paid -0.03.
PNL = PnlBreakdown(gross_pnl="10", trading_fees="0.12", funding="-0.03")


class FakeLearningMemory:
    """Mimics LearningExperienceMemory.record_outcome idempotency/state."""

    def __init__(self, fail_times: int = 0) -> None:
        self.calls: list[dict] = []
        self.recorded: dict[str, dict] = {}
        self.fail_times = fail_times

    def record_outcome(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("turso unavailable")
        event_id = kwargs["event_id"]
        if event_id in self.recorded:
            if self.recorded[event_id] != kwargs:
                raise ValueError("event_id reused with different content")
            return {"inserted": False, "event_type": "OUTCOME_LABELLED"}
        if any(k["experience_id"] == kwargs["experience_id"]
               for k in self.recorded.values()):
            raise ValueError("final outcome can be recorded only once")
        self.recorded[event_id] = kwargs
        return {"inserted": True, "event_type": "OUTCOME_LABELLED"}


def make_service(memory: FakeLearningMemory):
    store = InMemoryCloseStore()
    service = CloseOutcomeService(
        store, learning_memory_outcome_recorder(memory))
    return store, service


class CloseOutcomeTests(unittest.TestCase):
    def test_entry_to_exit_records_position_closed_then_outcome(self):
        memory = FakeLearningMemory()
        store, service = make_service(memory)
        result = service.record_position_closed(
            identity=IDENTITY, pnl=PNL, exit_reason="TAKE_PROFIT",
            history_ids=["hist-2", "hist-1"], exchange_net_pnl="9.85")
        self.assertEqual(result.status, "RECORDED")
        self.assertTrue(result.position_closed_inserted)
        self.assertTrue(result.outcome_inserted)
        self.assertEqual(result.net_pnl, "9.85")  # 10 - 0.12 - 0.03
        self.assertEqual(result.realized_result, "PROFIT")
        self.assertEqual(len(store.events), 1)
        event = next(iter(store.events.values()))
        self.assertEqual(event["event_type"], POSITION_CLOSED)
        self.assertEqual(event["payload"]["history_ids"], ["hist-1", "hist-2"])
        self.assertFalse(event["payload"]["outcome_recorded"])
        # Executor event-id convention, not alpha's ":final-outcome".
        self.assertEqual(result.outcome_event_id, "ch1v2-exp-1-outcome")
        call = memory.calls[0]
        self.assertEqual(call["realized_net_pnl"], 9.85)
        self.assertEqual(call["evidence"]["gross_pnl"], "10")
        self.assertEqual(call["evidence"]["funding"], "-0.03")
        self.assertEqual(call["evidence"]["position_id"], "pos-1")

    def test_duplicate_close_is_suppressed(self):
        memory = FakeLearningMemory()
        store, service = make_service(memory)
        first = service.record_position_closed(
            identity=IDENTITY, pnl=PNL, history_ids=["hist-1"])
        second = service.record_position_closed(
            identity=IDENTITY, pnl=PNL, history_ids=["hist-1"])
        self.assertEqual(first.status, "RECORDED")
        self.assertEqual(second.status, "ALREADY_RECORDED")
        self.assertFalse(second.position_closed_inserted)
        self.assertFalse(second.outcome_inserted)
        self.assertEqual(first.idempotency_key, second.idempotency_key)
        self.assertEqual(len(store.events), 1)
        self.assertEqual(len(memory.recorded), 1)
        self.assertEqual(store.alerts, {})

    def test_outcome_failure_alerts_and_retry_completes_once(self):
        memory = FakeLearningMemory(fail_times=1)
        store, service = make_service(memory)
        failed = service.record_position_closed(
            identity=IDENTITY, pnl=PNL, history_ids=["hist-1"])
        self.assertEqual(failed.status, "OUTCOME_RECORDING_FAILED")
        self.assertTrue(failed.retryable)
        self.assertTrue(failed.position_closed_inserted)  # close not lost
        self.assertTrue(failed.alert_inserted)
        self.assertEqual(len(store.alerts), 1)
        alert = next(iter(store.alerts.values()))
        self.assertEqual(alert["alert_type"], "OUTCOME_RECORDING_FAILED")
        self.assertEqual(alert["payload"]["error_type"], "RuntimeError")
        self.assertTrue(alert["payload"]["action_required"])

        retried = service.record_position_closed(
            identity=IDENTITY, pnl=PNL, history_ids=["hist-1"])
        self.assertEqual(retried.status, "RECORDED")
        self.assertFalse(retried.position_closed_inserted)  # no duplicate event
        self.assertTrue(retried.outcome_inserted)
        self.assertEqual(len(store.events), 1)
        self.assertEqual(len(memory.recorded), 1)

    def test_repeated_failure_alert_is_deduped(self):
        memory = FakeLearningMemory(fail_times=5)
        store, service = make_service(memory)
        for _ in range(3):
            result = service.record_position_closed(identity=IDENTITY, pnl=PNL)
            self.assertEqual(result.status, "OUTCOME_RECORDING_FAILED")
        self.assertEqual(len(store.alerts), 1)
        self.assertEqual(len(store.events), 1)

    def test_pnl_mismatch_alerts_and_records_no_outcome(self):
        memory = FakeLearningMemory()
        store, service = make_service(memory)
        result = service.record_position_closed(
            identity=IDENTITY, pnl=PNL, exchange_net_pnl="9.73")  # fees twice
        self.assertEqual(result.status, "PNL_MISMATCH")
        self.assertFalse(result.retryable)
        self.assertEqual(memory.calls, [])
        self.assertEqual(store.events, {})
        self.assertEqual(len(store.alerts), 1)
        self.assertEqual(result.detail["difference"], "0.12")

    def test_conflicting_payload_under_same_key_alerts(self):
        memory = FakeLearningMemory()
        store, service = make_service(memory)
        service.record_position_closed(identity=IDENTITY, pnl=PNL)
        conflict = service.record_position_closed(
            identity=IDENTITY,
            pnl=PnlBreakdown(gross_pnl="11", trading_fees="0.12", funding="-0.03"))
        self.assertEqual(conflict.status, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(len(store.events), 1)
        self.assertEqual(len(memory.recorded), 1)

    def test_identity_from_blofin_camel_case(self):
        identity = CloseIdentity.from_mapping({
            "experience_id": "e1", "signal_id": "s1", "clientOrderId": "c1",
            "orderId": "o1", "positionId": "p1", "instId": "eth-usdt"})
        self.assertEqual(identity.instrument_id, "ETH-USDT")
        self.assertEqual(identity.exchange_order_id, "o1")


class PnlTests(unittest.TestCase):
    def test_gross_minus_fees_plus_funding(self):
        cases = [
            # gross, fees, funding, net, result
            ("10", "0.12", "-0.03", "9.85", "PROFIT"),
            ("-5", "0.10", "0.02", "-5.08", "LOSS"),      # funding received
            ("0.10", "0.10", "0", "0.00", "BREAKEVEN"),
            ("0.05", "0.10", "-0.01", "-0.06", "LOSS"),   # gross win, net loss
        ]
        for gross, fees, funding, net, result in cases:
            pnl = PnlBreakdown(gross_pnl=gross, trading_fees=fees, funding=funding)
            self.assertEqual(pnl.net_pnl, Decimal(net))
            self.assertEqual(pnl.realized_result, result)

    def test_compare_against_exchange_net_without_double_deducting(self):
        # BloFin realizedPnl already net of fees+funding: 9.85 matches,
        # 9.85-0.12=9.73 (fee deducted again) must NOT match.
        self.assertTrue(compare_pnl(PNL, "9.85").matches)
        self.assertFalse(compare_pnl(PNL, "9.73").matches)
        self.assertTrue(compare_pnl(PNL, "9.850000001").matches)  # tolerance

    def test_negative_fee_rejected(self):
        with self.assertRaises(ValueError):
            PnlBreakdown(gross_pnl="1", trading_fees="-0.1")


def full_chain_records():
    return [
        {"source": "learning", "experience_id": "exp-1", "signal_id": "sig-1"},
        {"source": "orders", "experience_id": "exp-1", "signal_id": "sig-1",
         "client_order_id": "client1", "exchange_order_id": "exch-1",
         "position_id": "pos-1", "instrument_id": "BTC-USDT"},
        {"source": "exit_state", "position_id": "pos-1",
         "client_order_id": "client1", "exit_order_id": "exit-1"},
        {"source": "blofin_history", "positionId": "pos-1",
         "historyId": "hist-1", "instId": "BTC-USDT"},
    ]


class LinkageTests(unittest.TestCase):
    def test_full_chain_matches_across_sources(self):
        result = reconcile_linkages(full_chain_records())
        self.assertTrue(result.ok, result.as_dict())
        self.assertEqual(len(result.matched), 1)
        matched = result.matched[0]
        self.assertEqual(matched.ids["experience_id"], "exp-1")
        self.assertEqual(matched.ids["exit_order_id"], "exit-1")
        self.assertEqual(matched.history_ids, ["hist-1"])
        self.assertEqual(matched.idempotency_key,
                         linkage_idempotency_key(matched.ids))
        # Deterministic across runs / record order.
        again = reconcile_linkages(list(reversed(full_chain_records())))
        self.assertEqual(again.matched[0].idempotency_key,
                         matched.idempotency_key)

    def test_orphan_exit_and_unmatched_exceptions(self):
        result = reconcile_linkages([
            # Exit + history with no experience/signal/client upstream.
            {"source": "blofin_history", "positionId": "pos-orphan",
             "historyId": "hist-9", "exit_order_id": "exit-9",
             "instId": "ETH-USDT"},
            # Decision never linked to an order (alpha NO_LINKED_EXPERIENCE).
            {"source": "learning", "experience_id": "alpha:cycle1:SOL",
             "signal_id": "sig-orphan"},
        ])
        self.assertFalse(result.ok)
        self.assertEqual(result.matched, [])
        codes = {e.code for e in result.exceptions}
        self.assertIn("ORPHAN_EXIT_MISSING_EXPERIENCE_ID", codes)
        self.assertIn("ORPHAN_EXIT_MISSING_SIGNAL_ID", codes)
        self.assertIn("MISSING_POSITION_ID", codes)
        self.assertIn("MISSING_EXIT_ORDER_ID", codes)
        # Every exception carries a stable dedupe key.
        keys = [e.idempotency_key for e in result.exceptions]
        self.assertEqual(len(keys), len(set(keys)))
        rerun = reconcile_linkages([
            {"source": "blofin_history", "positionId": "pos-orphan",
             "historyId": "hist-9", "exit_order_id": "exit-9",
             "instId": "ETH-USDT"},
            {"source": "learning", "experience_id": "alpha:cycle1:SOL",
             "signal_id": "sig-orphan"},
        ])
        self.assertEqual({e.idempotency_key for e in rerun.exceptions}, set(keys))

    def test_conflicting_ids_are_exceptions_not_guesses(self):
        records = full_chain_records() + [
            # Same client order somehow linked to a second position/experience.
            {"source": "orders", "client_order_id": "client1",
             "position_id": "pos-2", "experience_id": "exp-2"},
        ]
        result = reconcile_linkages(records)
        codes = {e.code for e in result.exceptions}
        self.assertIn("CONFLICTING_POSITION_ID", codes)
        self.assertIn("CONFLICTING_EXPERIENCE_ID", codes)
        self.assertEqual(result.matched, [])

    def test_in_flight_position_without_exit_yet(self):
        records = [r for r in full_chain_records()
                   if r["source"] in ("learning", "orders")]
        result = reconcile_linkages(
            records,
            required_fields=("experience_id", "signal_id", "client_order_id",
                             "exchange_order_id", "position_id"))
        self.assertTrue(result.ok, result.as_dict())
        self.assertEqual(len(result.matched), 1)

    def test_empty_record_and_record_object_input(self):
        result = reconcile_linkages([
            LinkageRecord(source="orders", instrument_id="BTC-USDT"),
            *full_chain_records(),
        ])
        self.assertEqual([e.code for e in result.exceptions], ["EMPTY_RECORD"])
        self.assertEqual(len(result.matched), 1)
        self.assertEqual(result.summary()["matched_count"], 1)


if __name__ == "__main__":
    unittest.main()
