import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from unittest import mock  # noqa: E402

import risk_gate  # noqa: E402
from tier1_monitor import Tier1Monitor  # noqa: E402

SCALE = {"amount": 10.0, "fee": 1.0, "qty": 2.0}
BASE = {"amount": 100.0, "fee": 5.0, "qty": 20.0}
K = {p: 1.0 * s for p, s in SCALE.items()}
H = {p: 6.0 * s for p, s in SCALE.items()}
MU0 = dict(BASE)


def payload(id_field="user_id", **overrides):
    values = dict(BASE)
    values.update(overrides)
    return {id_field: 7, **values, "status": "ok", "paid": True, "note": None}


def monitor(**kw):
    args = dict(fields=["amount", "fee", "qty"], k=K, h=H, mu0=MU0)
    args.update(kw)
    return Tier1Monitor(**args)


class PerFieldTests(unittest.TestCase):
    def test_a_shift_in_one_field_alarms_only_that_field(self):
        mon = monitor()
        self.assertIsNone(mon.observe(payload()))
        cand = mon.observe(payload(fee=5.0 + 30))
        self.assertEqual((cand.drift_type, cand.source, cand.detail["field"]), ("semantic", "cusum", "fee"))
        self.assertEqual([f["path"] for f in cand.detail["fields"]], ["fee"])

    def test_two_fields_drifting_together_give_one_incident_listing_both(self):
        mon = monitor()
        cand = mon.observe(payload(amount=100 + 80, qty=20 + 40))
        self.assertEqual(sorted(f["path"] for f in cand.detail["fields"]), ["amount", "qty"])
        self.assertEqual(cand.drift_type, "semantic")

    def test_the_default_single_field_monitor_misses_a_shift_in_another_field(self):
        mon = Tier1Monitor(field_path="amount", k=10, h=60, mu0=100)
        self.assertIsNone(mon.observe(payload()))
        self.assertIsNone(mon.observe(payload(fee=5.0 + 30, qty=20.0 + 40)))

    def test_fields_do_not_interfere_with_each_other(self):
        mon = monitor()
        for _ in range(50):
            self.assertIsNone(mon.observe(payload()))
        cand = mon.observe(payload(amount=100 + 80))
        self.assertEqual([f["path"] for f in cand.detail["fields"]], ["amount"])
        self.assertEqual(mon._states["fee"].s_pos, 0.0)

    def test_no_false_alarm_on_stationary_noise_in_all_fields(self):
        rng = random.Random(11)
        mon = monitor(k={p: 2 * s for p, s in SCALE.items()}, h={p: 12 * s for p, s in SCALE.items()})
        for _ in range(300):
            noisy = {p: rng.gauss(BASE[p], SCALE[p]) for p in BASE}
            self.assertIsNone(mon.observe(payload(**noisy)))

    def test_explicit_fields_with_a_scalar_mu0_and_a_missing_field(self):
        mon = Tier1Monitor(fields=["amount", "absent"], k=5, h=50, mu0=100)
        cand = mon.observe({"amount": 9900.0})
        self.assertEqual(cand.detail["field"], "amount")

    def test_dict_settings_support_a_star_default(self):
        mon = Tier1Monitor(fields=["a", "b"], k={"*": 1, "b": 3}, h={"*": 10, "b": 30}, mu0=0)
        self.assertEqual((mon._states["a"].k, mon._states["a"].h), (1.0, 10.0))
        self.assertEqual((mon._states["b"].k, mon._states["b"].h), (3.0, 30.0))
        self.assertEqual(mon._states["b"].budget, 30.0)          # budget defaults to h per field


class AutoDiscoveryTests(unittest.TestCase):
    def test_numeric_fields_are_found_and_start_from_their_first_value(self):
        mon = Tier1Monitor(fields="auto", k=1, h=10)
        mon.observe({"amount": 100.0, "fee": 5.0, "name": "x", "nested": {"total": 7}})
        self.assertEqual(sorted(mon._states), ["amount", "fee", "nested.total"])
        self.assertEqual(mon._states["fee"].baseline, 5.0)

    def test_a_scalar_mu0_is_ignored_in_auto_mode(self):
        mon = Tier1Monitor(fields="auto", k=1, h=10, mu0=100)
        self.assertIsNone(mon.observe({"fee": 5.0}))             # not compared with 100
        self.assertEqual(mon._states["fee"].baseline, 5.0)

    def test_a_shift_in_a_discovered_field_alarms(self):
        mon = Tier1Monitor(fields="auto", k=1, h=10)
        mon.observe({"amount": 100.0, "fee": 5.0})
        cand = mon.observe({"amount": 100.0, "fee": 25.0})
        self.assertEqual(cand.detail["field"], "fee")

    def test_excluded_fields_are_not_tracked(self):
        mon = Tier1Monitor(fields="auto", k=1, h=10, exclude=("ts", "meta"))
        mon.observe({"amount": 1.0, "ts": 1, "meta": {"n": 3}})
        self.assertEqual(sorted(mon._states), ["amount"])
        self.assertIsNone(mon.observe({"amount": 1.0, "ts": 10**9, "meta": {"n": 999}}))

    def test_a_dict_mu0_gives_a_known_baseline_in_auto_mode(self):
        mon = Tier1Monitor(fields="auto", k=1, h=10, mu0={"fee": 5.0})
        cand = mon.observe({"fee": 50.0})
        self.assertEqual(cand.detail["field"], "fee")


class MixedTypeTests(unittest.TestCase):
    def test_non_numeric_values_never_reach_the_cusum_and_never_crash(self):
        mon = Tier1Monitor(fields="auto", k=1, h=10)
        body = {"amount": 5.0, "name": "x", "paid": True, "note": None, "tags": ["a", "b"],
                "prices": [1, 2, 3], "nested": {"label": "y", "n": 4}}
        for _ in range(5):
            self.assertIsNone(mon.observe(body))
        self.assertEqual(sorted(mon._states), ["amount", "nested.n"])    # no booleans, strings, nulls or list items

    def test_a_numeric_field_turning_into_a_string_is_skipped_not_fatal(self):
        mon = monitor()
        mon.observe(payload())
        self.assertIsNone(mon.observe(payload(fee="5.0")))

    def test_type_tracking_flags_a_type_change_as_syntactic(self):
        mon = monitor(track_types=True)
        mon.observe(payload())
        cand = mon.observe(payload(fee="5.0"))
        self.assertEqual((cand.drift_type, cand.source), ("syntactic", "fingerprint"))
        self.assertIn("fee:number", cand.detail["removed"])
        self.assertIn("fee:string", cand.detail["added"])

    def test_int_and_float_are_the_same_type(self):
        mon = monitor(track_types=True)
        mon.observe(payload(amount=100))
        self.assertIsNone(mon.observe(payload(amount=100.5)))

    def test_without_type_tracking_a_type_change_is_not_a_structural_change(self):
        mon = monitor()
        mon.observe(payload())
        self.assertIsNone(mon.observe(payload(note="now a string")))

    def test_null_to_value_is_a_type_change_only_when_tracking_types(self):
        mon = monitor(track_types=True)
        mon.observe(payload())
        self.assertEqual(mon.observe({**payload(), "note": "x"}).drift_type, "syntactic")


class SimultaneousDriftTests(unittest.TestCase):
    def test_structure_and_value_drift_in_one_event_is_one_combined_incident(self):
        mon = monitor()
        mon.observe(payload())
        cand = mon.observe(payload(id_field="user_uuid", fee=5.0 + 30))
        self.assertEqual(cand.drift_type, "semantic")            # the stricter class wins
        self.assertEqual(cand.source, "fingerprint+cusum")
        self.assertEqual(cand.detail["components"], ["syntactic", "semantic"])
        self.assertEqual((cand.detail["added"], cand.detail["removed"]), (["user_uuid"], ["user_id"]))
        self.assertEqual(cand.detail["field"], "fee")
        self.assertEqual(cand.step, 2)

    def test_a_combined_incident_can_never_auto_merge(self):
        mon = monitor()
        mon.observe(payload())
        cand = mon.observe(payload(id_field="user_uuid", fee=5.0 + 30))
        decision = risk_gate.decide(cand.drift_type, True, cand.budget_exceeded, False)
        self.assertEqual(decision.route, risk_gate.CONFIRM)

    def test_structure_only_is_still_syntactic_in_multi_field_mode(self):
        mon = monitor()
        mon.observe(payload())
        cand = mon.observe(payload(id_field="user_uuid"))
        self.assertEqual((cand.drift_type, cand.source), ("syntactic", "fingerprint"))
        self.assertNotIn("components", cand.detail)

    def test_single_field_mode_keeps_the_literal_algorithm(self):
        # Algorithm 1 skips the CUSUM on a structural-change event: syntactic now, semantic one event later
        mon = Tier1Monitor(field_path="fee", k=1, h=6, mu0=5)
        mon.observe(payload())
        first = mon.observe(payload(id_field="user_uuid", fee=5.0 + 30))
        self.assertEqual(first.drift_type, "syntactic")
        second = mon.observe(payload(id_field="user_uuid", fee=5.0 + 30))
        self.assertEqual(second.drift_type, "semantic")

    def test_joint_mode_can_be_switched_on_for_a_single_field(self):
        mon = Tier1Monitor(field_path="fee", k=1, h=6, mu0=5, joint=True)
        mon.observe(payload())
        cand = mon.observe(payload(id_field="user_uuid", fee=5.0 + 30))
        self.assertEqual(cand.source, "fingerprint+cusum")

    def test_budget_only_trip_together_with_a_structure_change(self):
        mon = monitor(h={p: 10_000.0 for p in BASE}, budget={p: 50.0 for p in BASE})
        for n in range(1, 4):                      # fee: k = 1, so S_n = 5, 16, 33 ...
            self.assertIsNone(mon.observe(payload(fee=5.0 + 6 * n)))
        cand = mon.observe(payload(id_field="user_uuid", fee=5.0 + 6 * 4))   # ... S_4 = 56 > 50
        self.assertEqual((cand.drift_type, cand.source), ("semantic", "fingerprint+budget"))
        self.assertTrue(cand.budget_exceeded)


class PerFieldBudgetTests(unittest.TestCase):
    def ramp(self, mon, field, delta, n=20):
        for i in range(1, n + 1):
            mon.observe(payload(**{field: BASE[field] + delta * i}))

    def test_a_slow_ramp_on_one_field_exceeds_only_that_fields_budget(self):
        mon = monitor(h={p: 10_000.0 for p in BASE}, budget={p: 50.0 for p in BASE})
        self.ramp(mon, "fee", 6.0)
        self.assertTrue(mon.budget_exceeded)
        fields = mon.snapshot()["fields"]
        self.assertTrue(fields["fee"]["exceeded"])
        self.assertFalse(fields["amount"]["exceeded"])
        self.assertFalse(fields["qty"]["exceeded"])

    def test_snapshot_headline_is_the_field_closest_to_its_limit(self):
        mon = monitor(h={p: 10_000.0 for p in BASE}, budget={"amount": 50.0, "fee": 50.0, "qty": 50.0})
        self.ramp(mon, "qty", 4.0, n=4)
        snap = mon.snapshot()
        self.assertEqual(snap["statistic"], snap["fields"]["qty"]["statistic"])
        self.assertEqual(sorted(snap["fields"]), ["amount", "fee", "qty"])

    def test_budget_exceeded_on_any_field_is_reported_on_later_candidates(self):
        mon = monitor()
        mon.observe(payload(fee=5.0 + 300))
        cand = mon.observe(payload(id_field="user_uuid"))
        self.assertTrue(cand.budget_exceeded)

    def test_confirm_baseline_with_a_number_clears_every_budget(self):
        mon = monitor()
        mon.observe(payload(fee=5.0 + 300, amount=100 + 800))
        mon.confirm_baseline()
        self.assertFalse(mon.budget_exceeded)
        self.assertEqual(mon._states["fee"].baseline, 5.0)       # None keeps the baselines

    def test_confirm_baseline_with_a_dict_rebases_chosen_fields(self):
        mon = monitor()
        mon.observe(payload(fee=5.0 + 300))
        mon.confirm_baseline(mu0={"fee": 305.0})
        self.assertEqual(mon._states["fee"].baseline, 305.0)
        self.assertEqual(mon._states["amount"].baseline, 100.0)
        for _ in range(10):
            mon.observe(payload(fee=305.0))
        self.assertFalse(mon.budget_exceeded)

    def test_single_field_snapshot_is_unchanged(self):
        mon = Tier1Monitor(k=5, h=50, mu0=100)
        snap = mon.snapshot()
        self.assertEqual((snap["statistic"], snap["budget"], snap["exceeded"], snap["baseline"]),
                         (0.0, 50.0, False, 100.0))
        self.assertEqual(list(snap["fields"]), ["amount_charged"])

    def test_an_empty_auto_monitor_has_a_sane_snapshot(self):
        snap = Tier1Monitor(fields="auto").snapshot()
        self.assertEqual((snap["statistic"], snap["exceeded"], snap["fields"]), (0.0, False, {}))


class FromEnvTests(unittest.TestCase):
    def build(self, **env):
        with mock.patch.dict(os.environ, env, clear=False):
            for key in ("TIER1_FIELDS", "TIER1_TRACK_TYPES", "TIER1_EXCLUDE", "TIER1_MU0"):
                if key not in env:
                    os.environ.pop(key, None)
            return Tier1Monitor.from_env()

    def test_default_is_the_single_field_monitor(self):
        mon = self.build()
        self.assertIsNone(mon.fields)
        self.assertEqual((mon.field_path, mon.mu0, mon.joint, mon.track_types), ("amount_charged", 100.0, False, False))

    def test_a_field_list(self):
        mon = self.build(TIER1_FIELDS="amount, fee ,qty")
        self.assertEqual(mon.fields, ["amount", "fee", "qty"])
        self.assertTrue(mon.joint)
        self.assertEqual(sorted(mon._states), ["amount", "fee", "qty"])
        self.assertIsNone(mon._states["fee"].baseline)     # first observation, not the single-field default

    def test_auto_with_exclusions_and_type_tracking(self):
        mon = self.build(TIER1_FIELDS="AUTO", TIER1_EXCLUDE="ts, meta", TIER1_TRACK_TYPES="1")
        self.assertEqual((mon.fields, mon.exclude, mon.track_types), ("auto", ("ts", "meta"), True))

    def test_an_explicit_mu0_is_kept_with_a_field_list(self):
        mon = self.build(TIER1_FIELDS="amount,fee", TIER1_MU0="50")
        self.assertEqual(mon._states["fee"].baseline, 50.0)

    def test_type_tracking_needs_the_literal_value_1(self):
        self.assertFalse(self.build(TIER1_TRACK_TYPES="true").track_types)


if __name__ == "__main__":
    unittest.main()
