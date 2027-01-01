import sys, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from crypto_super_radar.scheduled_proof import (CycleRecord, DuplicateGuard, WorkflowRun, build_cycle_id,
                             duplicate_guard, match_runs_to_cycles, run_id_from_cycle_id,
                             verdict_three_consecutive)
from crypto_super_radar.dashboard_heartbeat import DashboardHeartbeat, classify

T0 = datetime(2027, 1, 1, 0, 7, tzinfo=timezone.utc)
def run(rid, mins, event="schedule", conclusion="success", status="completed"):
    return WorkflowRun(rid, event, T0 + timedelta(minutes=mins), status, conclusion,
                       "staging/challenge1-integration-2026-11-16", "scheduler")
def cyc(cid, mins, status="CYCLE_COMPLETED", rid=None):
    return CycleRecord(cid, T0 + timedelta(minutes=mins), T0 + timedelta(minutes=mins + 3), status, rid)

class ScheduledMatching(unittest.TestCase):
    def test_exact_match_via_embedded_run_id(self):
        cid = build_cycle_id(12345, 2)
        self.assertEqual(run_id_from_cycle_id(cid), 12345)
        [m] = match_runs_to_cycles([run(12345, 0)], [cyc(cid, 4)])
        self.assertEqual((m.proof, m.cycle_id), ("EXACT", cid))
    def test_exact_match_via_recorded_run_id(self):
        [m] = match_runs_to_cycles([run(7, 0)], [cyc("uuidhex", 4, rid=7)])
        self.assertEqual(m.proof, "EXACT")
    def test_time_window_unique_uuid_cycle(self):  # today's reality: uuid cycle_id
        [m] = match_runs_to_cycles([run(7, 0)], [cyc("aabbcc", 6)])
        self.assertEqual(m.proof, "TIME_WINDOW")
    def test_ambiguous_two_cycles_in_window_not_guessed(self):
        [m] = match_runs_to_cycles([run(7, 0)], [cyc("a", 3), cyc("b", 8)])
        self.assertEqual((m.proof, m.cycle_id), ("AMBIGUOUS", None))
    def test_unmatched_when_no_cycle(self):
        [m] = match_runs_to_cycles([run(7, 0)], [cyc("a", 90)])
        self.assertEqual(m.proof, "UNMATCHED")
    def test_cycle_claimed_once_across_runs(self):
        ms = match_runs_to_cycles([run(1, 0), run(2, 15)], [cyc("only", 5)])
        self.assertEqual([m.proof for m in ms], ["TIME_WINDOW", "UNMATCHED"])
    def test_three_consecutive_pass_exact(self):
        runs = [run(101, 0), run(102, 15), run(103, 30)]
        cycles = [cyc(build_cycle_id(r.run_id), m + 4) for r, m in zip(runs, (0, 15, 30))]
        v = verdict_three_consecutive(runs, cycles, require_exact=True)
        self.assertEqual((v["verdict"], v["proof_level"]), ("PASS", "EXACT"))
    def test_three_consecutive_pass_time_window_but_not_exact(self):
        runs = [run(101, 0), run(102, 15), run(103, 30)]
        cycles = [cyc(f"uuid{m}", m + 4) for m in (0, 15, 30)]
        self.assertEqual(verdict_three_consecutive(runs, cycles)["verdict"], "PASS")
        self.assertEqual(verdict_three_consecutive(runs, cycles, require_exact=True)["verdict"], "FAIL")
    def test_missed_slot_breaks_consecutive(self):
        runs = [run(101, 0), run(102, 15), run(103, 45)]  # 30m gap = missed slot
        cycles = [cyc(build_cycle_id(r.run_id), m + 4) for r, m in zip(runs, (0, 15, 45))]
        v = verdict_three_consecutive(runs, cycles)
        self.assertEqual(v["verdict"], "FAIL"); self.assertTrue(any("missed" in r for r in v["reasons"]))
    def test_failed_or_skipped_run_fails(self):  # e.g. dispatch without YES => skipped job
        runs = [run(101, 0), run(102, 15, conclusion="skipped"), run(103, 30)]
        cycles = [cyc(build_cycle_id(101), 4), cyc(build_cycle_id(103), 34)]
        self.assertEqual(verdict_three_consecutive(runs, cycles)["verdict"], "FAIL")
    def test_manual_dispatch_does_not_count_as_scheduled(self):
        runs = [run(101, 0), run(102, 15, event="workflow_dispatch"), run(103, 30)]
        self.assertEqual(verdict_three_consecutive(runs, [])["verdict"], "INSUFFICIENT")
    def test_insufficient(self):
        self.assertEqual(verdict_three_consecutive([run(1, 0)], [])["verdict"], "INSUFFICIENT")
    def test_duplicate_dispatch_guard(self):
        problems = duplicate_guard([run(1, 0), run(2, 3)], [])
        self.assertTrue(any("duplicate dispatch" in p for p in problems))
    def test_duplicate_execution_guard(self):
        problems = duplicate_guard([run(1, 0)], [cyc("gh1-a1", 2), cyc("gh1-a1-x", 3)])
        self.assertTrue(any("duplicate execution" in p for p in problems))
    def test_claim_guard_first_wins(self):
        g = DuplicateGuard()
        self.assertTrue(g.claim(1, "c1")); self.assertFalse(g.claim(1, "c2"))
        self.assertFalse(g.claim(2, "c1")); self.assertTrue(g.claim(2, "c2"))

class DashboardHeartbeatTests(unittest.TestCase):
    def live_tracker(self):
        h = DashboardHeartbeat()
        snap = h.record_fetch(T0, ok=True, worker_heartbeat_at=T0, last_data_at=T0)
        self.assertEqual(snap["status"], "LIVE"); self.assertTrue(snap["is_live"])
        return h
    def test_disconnect_fetch_failure(self):
        h = self.live_tracker()
        snap = h.record_fetch(T0 + timedelta(minutes=1), ok=False)
        self.assertEqual(snap["status"], "DISCONNECTED"); self.assertFalse(snap["is_live"])
        self.assertEqual(snap["last_data_at_utc"], T0.isoformat())  # last-data still shown
    def test_disconnect_dashboard_heartbeat_stops(self):
        h = self.live_tracker()  # no more beats: dashboard process down
        snap = h.snapshot(T0 + timedelta(minutes=5))
        self.assertEqual(snap["status"], "DISCONNECTED")
    def test_worker_stop_goes_stale_not_live(self):
        h = self.live_tracker()
        t = T0 + timedelta(minutes=50)  # dashboard+fetch fine, worker hb 50m old
        snap = h.record_fetch(t, ok=True, worker_heartbeat_at=T0, last_data_at=T0)
        self.assertEqual(snap["status"], "STALE")
        self.assertTrue(any("worker stopped" in r for r in snap["reasons"]))
    def test_delay_data_old_but_worker_fresh(self):
        h = DashboardHeartbeat(); t = T0 + timedelta(minutes=40)
        snap = h.record_fetch(t, ok=True, worker_heartbeat_at=t,
                              last_data_at=T0)  # feed delayed 40m
        self.assertEqual(snap["status"], "STALE")
        self.assertTrue(any("delayed" in r for r in snap["reasons"]))
    def test_recovery_after_disconnect_and_worker_restart(self):
        h = self.live_tracker()
        h.record_fetch(T0 + timedelta(minutes=1), ok=False)
        t = T0 + timedelta(minutes=60)
        snap = h.record_fetch(t, ok=True, worker_heartbeat_at=t, last_data_at=t)
        self.assertEqual(snap["status"], "LIVE")
        self.assertEqual([x["to"] for x in snap["transitions"]],
                         ["LIVE", "DISCONNECTED", "LIVE"])
    def test_stored_alone_never_live_even_if_fresh(self):
        r = classify(now=T0, dashboard_heartbeat_at=T0, worker_heartbeat_at=T0,
                     last_data_at=T0, fetch_ok=True, source="stored")
        self.assertEqual(r["status"], "STALE"); self.assertFalse(r["is_live"])
        r2 = classify(now=T0, dashboard_heartbeat_at=T0, worker_heartbeat_at=T0,
                      last_data_at=T0, fetch_ok=None, source="live")
        self.assertEqual(r2["status"], "STALE")
    def test_no_data_no_heartbeat_disconnected(self):
        r = classify(now=T0, dashboard_heartbeat_at=T0, fetch_ok=True)
        self.assertEqual(r["status"], "DISCONNECTED")
    def test_future_timestamp_untrusted(self):
        r = classify(now=T0, dashboard_heartbeat_at=T0, fetch_ok=True,
                     worker_heartbeat_at=T0 + timedelta(hours=2), last_data_at=T0)
        self.assertEqual(r["status"], "STALE")

if __name__ == "__main__":
    unittest.main()
