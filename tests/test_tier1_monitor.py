import os
import random
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from tier1_monitor import Tier1Monitor, flatten_fields  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
