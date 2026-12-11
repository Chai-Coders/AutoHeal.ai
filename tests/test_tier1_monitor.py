import os
import random
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from tier1_monitor import Tier1Monitor, closed_form_detection_step, flatten_fields  # noqa: E402


def resp(amount, **extra):
    body = {"status": "ok", "amount_charged": amount}
    body.update(extra)
    return body


class FlattenTests(unittest.TestCase):
    def test_nested_and_lists(self):
        paths = flatten_fields({"a": 1, "t": {"x": 2, "y": {"z": 3}}, "l": [{"q": 1}, {"r": 2}]})
        self.assertEqual(
            paths,
            frozenset({"a", "t", "t.x", "t.y", "t.y.z", "l", "l[].q", "l[].r"}),
        )

    def test_value_changes_do_not_change_fingerprint(self):
        self.assertEqual(flatten_fields({"a": 1, "b": 2}), flatten_fields({"a": 9, "b": 8}))


class MonitorTests(unittest.TestCase):
    def test_no_false_alarm_on_stationary_noise(self):
        rng = random.Random(7)
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        for _ in range(5000):
            self.assertIsNone(mon.observe(resp(rng.gauss(100, 1.0))))

    def test_100x_jump_flags_on_first_sample(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        cand = mon.observe(resp(9900.0))
        self.assertIsNotNone(cand)
        self.assertEqual(cand.drift_type, "semantic")
        self.assertEqual(cand.source, "cusum")
        self.assertEqual(cand.step, 1)
        self.assertAlmostEqual(cand.statistic, 9900 - 100 - 5)

    def test_without_mu0_first_sample_sets_reference(self):
        mon = Tier1Monitor(k=5, h=50, mu0=None)
        self.assertIsNone(mon.observe(resp(99.0)))
        cand = mon.observe(resp(9900.0))
        self.assertEqual(cand.drift_type, "semantic")
        self.assertEqual(cand.step, 2)

    def test_downward_jump_flags(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        cand = mon.observe(resp(1.0))
        self.assertEqual(cand.drift_type, "semantic")
        self.assertEqual(cand.detail["direction"], "down")
        self.assertLess(cand.statistic, 0)

    def test_renamed_field_flags_syntactic(self):
        mon = Tier1Monitor(mu0=100)
        self.assertIsNone(mon.observe(resp(100.0)))
        cand = mon.observe({"status": "ok", "total_amount": 100.0})
        self.assertEqual(cand.drift_type, "syntactic")
        self.assertEqual(cand.source, "fingerprint")
        self.assertEqual(cand.detail["added"], ["total_amount"])
        self.assertEqual(cand.detail["removed"], ["amount_charged"])
        self.assertEqual(cand.step, 2)

    def test_syntactic_alarm_updates_fingerprint(self):
        mon = Tier1Monitor(mu0=100)
        mon.observe(resp(100.0))
        self.assertIsNotNone(mon.observe({"status": "ok", "total_amount": 100.0}))
        self.assertIsNone(mon.observe({"status": "ok", "total_amount": 100.0}))

    def test_nested_restructure_flags_syntactic(self):
        mon = Tier1Monitor(mu0=100)
        mon.observe({"user_id": 1, "amount_charged": 100.0})
        cand = mon.observe({"transaction": {"total_amount": 100.0, "user_uuid": "x"}})
        self.assertEqual(cand.drift_type, "syntactic")

    def test_cusum_resets_after_alarm(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        self.assertIsNotNone(mon.observe(resp(9900.0)))
        self.assertEqual((mon.s_pos, mon.s_neg), (0.0, 0.0))
        self.assertEqual(mon.target, 9900.0)
        # the new level is now the reference: no further alarms
        for _ in range(50):
            self.assertIsNone(mon.observe(resp(9900.0)))

    def test_small_shift_below_allowance_never_alarms(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        for _ in range(2000):
            self.assertIsNone(mon.observe(resp(104.0)))

    def test_nested_numeric_field_path(self):
        mon = Tier1Monitor(field_path="transaction.amount_charged", mu0=100)
        cand = mon.observe({"transaction": {"amount_charged": 9900.0}})
        self.assertEqual(cand.drift_type, "semantic")

    def test_missing_or_non_numeric_field_is_skipped(self):
        for body in ({"status": "ok"}, resp("9900"), resp(True), resp(None)):
            mon = Tier1Monitor(mu0=100)
            self.assertIsNone(mon.observe(body))
            self.assertIsNone(mon.observe(body))

    def test_step_counts_every_event(self):
        mon = Tier1Monitor(mu0=100)
        for _ in range(9):
            mon.observe(resp(100.0))
        self.assertEqual(mon.observe(resp(9900.0)).step, 10)

    def test_from_env(self):
        env = {"TIER1_K": "2", "TIER1_H": "20", "TIER1_MU0": "50", "TIER1_FIELD": "total"}
        with mock.patch.dict(os.environ, env):
            mon = Tier1Monitor.from_env()
        self.assertEqual((mon.k, mon.h, mon.mu0, mon.field_path), (2.0, 20.0, 50.0, "total"))

    def test_reset(self):
        mon = Tier1Monitor(mu0=100)
        mon.observe(resp(9900.0))
        mon.reset()
        self.assertEqual(mon.step, 0)
        self.assertEqual(mon.target, 100.0)
        self.assertIsNotNone(mon.observe(resp(9900.0)))



def ramp(mon, delta, n=20, mu0=100.0):
    """ Feed mu0 + delta*i for i=1..n; return (budget trajectory, first candidates by step). """
    traj, cands = [], {}
    for i in range(1, n + 1):
        c = mon.observe(resp(mu0 + delta * i))
        traj.append(mon.b_pos)
        if c is not None:
            cands[i] = c
    return traj, cands


def first_budget_step(delta, **kw):
    mon = Tier1Monitor(k=5, h=50, mu0=100, **kw)
    for i in range(1, 101):
        mon.observe(resp(100.0 + delta * i))
        if mon.budget_exceeded:
            return i
    return None


class ClosedFormTests(unittest.TestCase):
    def test_paper_detection_steps(self):
        self.assertEqual(closed_form_detection_step(6.0, 5, 50), 5)
        self.assertEqual(closed_form_detection_step(1.5, 5, 50), 12)
        self.assertEqual(closed_form_detection_step(3.0, 5, 50), 8)

    def test_delta_3_boundary(self):
        # S_7 = 49 < 50 <= S_8
        s = lambda n: 3.0 * n * (n + 1) / 2 - 5 * n
        self.assertEqual(s(7), 49.0)
        self.assertEqual(s(8), 68.0)

    def test_never_detected(self):
        self.assertIsNone(closed_form_detection_step(0, 5, 50))
        self.assertIsNone(closed_form_detection_step(-2, 5, 50))


class BudgetTests(unittest.TestCase):
    def test_delta_6_trajectory_matches_closed_form(self):
        traj, _ = ramp(Tier1Monitor(k=5, h=50, mu0=100), 6.0)
        for n, value in enumerate(traj, start=1):
            self.assertAlmostEqual(value, 3 * n * n - 2 * n)

    def test_delta_6_trips_at_step_5(self):
        self.assertEqual(first_budget_step(6.0), 5)
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        _, cands = ramp(mon, 6.0, n=5)
        self.assertTrue(cands[5].budget_exceeded)
        self.assertFalse(any(c.budget_exceeded for step, c in cands.items() if step < 5))

    def test_delta_1_5_trips_at_12(self):
        self.assertEqual(first_budget_step(1.5), 12)

    def test_delta_3_clipping_trips_one_step_before_closed_form(self):
        # The live statistic clips at 0 (max(0, .)); the closed form does not.
        # First term is 3 - 5 = -2, clipped to 0, so S_7 = 51 > 50 (closed form: 49).
        self.assertEqual(first_budget_step(3.0), 7)
        self.assertEqual(closed_form_detection_step(3.0, 5, 50), 8)

    def test_budget_only_candidate_when_local_cusum_is_quiet(self):
        mon = Tier1Monitor(k=5, h=10_000, mu0=100, budget=50)
        _, cands = ramp(mon, 6.0)
        self.assertEqual(cands[5].source, "budget")
        self.assertEqual(cands[5].drift_type, "semantic")
        self.assertTrue(cands[5].budget_exceeded)
        self.assertEqual(sorted(cands), [5])  # announced once

    def test_alarm_does_not_reset_budget(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        cand = mon.observe(resp(9900.0))
        self.assertEqual(cand.drift_type, "semantic")
        self.assertEqual((mon.s_pos, mon.s_neg), (0.0, 0.0))
        self.assertGreater(mon.b_pos, 50)
        self.assertTrue(mon.budget_exceeded)

    def test_later_candidates_carry_budget_exceeded(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        mon.observe(resp(9900.0))
        cand = mon.observe({"status": "ok", "total_amount": 9900.0})
        self.assertEqual(cand.drift_type, "syntactic")
        self.assertTrue(cand.budget_exceeded)

    def test_budget_is_not_exceeded_by_stationary_noise(self):
        rng = random.Random(3)
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        for _ in range(5000):
            mon.observe(resp(rng.gauss(100, 1.0)))
        self.assertFalse(mon.budget_exceeded)

    def test_confirm_baseline_clears_budget(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        mon.observe(resp(9900.0))
        mon.confirm_baseline()
        self.assertFalse(mon.budget_exceeded)
        self.assertEqual((mon.b_pos, mon.b_neg), (0.0, 0.0))
        self.assertEqual(mon.baseline, 100.0)

    def test_confirm_baseline_can_rebase(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        mon.observe(resp(9900.0))
        mon.confirm_baseline(mu0=9900.0)
        self.assertEqual(mon.baseline, 9900.0)
        for _ in range(20):
            self.assertIsNone(mon.observe(resp(9900.0)))
        self.assertFalse(mon.budget_exceeded)

    def test_budget_never_cleared_without_confirm_baseline(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        mon.observe(resp(9900.0))
        with mock.patch.object(Tier1Monitor, "confirm_baseline") as confirm:
            for _ in range(10):
                mon.observe(resp(9900.0))
            confirm.assert_not_called()
        self.assertTrue(mon.budget_exceeded)

    def test_budget_defaults_to_h_and_reads_env(self):
        self.assertEqual(Tier1Monitor(h=30).budget, 30.0)
        with mock.patch.dict(os.environ, {"TIER1_BUDGET": "70"}):
            self.assertEqual(Tier1Monitor.from_env().budget, 70.0)

    def test_downward_ramp_trips_budget(self):
        mon = Tier1Monitor(k=5, h=10_000, mu0=100, budget=50)
        for i in range(1, 21):
            mon.observe(resp(100.0 - 6.0 * i))
        self.assertTrue(mon.budget_exceeded)

    def test_without_mu0_baseline_is_first_observation(self):
        mon = Tier1Monitor(k=5, h=50, mu0=None)
        mon.observe(resp(200.0))
        self.assertEqual(mon.baseline, 200.0)


class SnapshotTests(unittest.TestCase):
    def test_snapshot_reports_the_budget_state(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        snap = mon.snapshot()
        self.assertEqual((snap["statistic"], snap["budget"], snap["exceeded"], snap["baseline"]), (0.0, 50.0, False, 100.0))
        mon.observe(resp(9900.0))
        snap = mon.snapshot()
        self.assertTrue(snap["exceeded"])
        self.assertAlmostEqual(snap["statistic"], 9795.0)
        self.assertEqual(snap["observed"], 1)

    def test_snapshot_uses_the_larger_side_for_a_downward_drift(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        mon.observe(resp(1.0))
        self.assertAlmostEqual(mon.snapshot()["statistic"], 94.0)


class OverheadTests(unittest.TestCase):
    def test_observe_records_its_own_cost(self):
        mon = Tier1Monitor(mu0=100)
        self.assertEqual(mon.overhead_ms(), 0.0)
        for _ in range(100):
            mon.observe(resp(100.0))
        self.assertEqual(mon.observe_count, 100)
        self.assertGreater(mon.observe_total_s, 0.0)
        self.assertGreater(mon.last_observe_s, 0.0)
        self.assertAlmostEqual(mon.overhead_ms(), 1000 * mon.observe_total_s / 100)

    def test_overhead_is_counted_for_alarms_too(self):
        mon = Tier1Monitor(mu0=100)
        mon.observe(resp(9900.0))
        self.assertEqual(mon.observe_count, 1)

    def test_per_request_overhead_is_far_below_a_millisecond_scale_budget(self):
        mon = Tier1Monitor(mu0=100)
        for _ in range(2000):
            mon.observe(resp(100.0))
        self.assertLess(mon.overhead_ms(), 5.0)   # generous bound; typically well under 0.1 ms

    def test_reset_keeps_cumulative_overhead_counters_consistent(self):
        mon = Tier1Monitor(mu0=100)
        mon.observe(resp(100.0))
        mon.reset()
        self.assertEqual(mon.observe_count, 0)
        self.assertEqual(mon.observe_total_s, 0.0)


if __name__ == "__main__":
    unittest.main()
