import itertools
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from risk_gate import AUTO_MERGE, CONFIRM, decide  # noqa: E402

BOOLS = (True, False)
DRIFT_TYPES = ("syntactic", "semantic")


def expected(drift_type, shadow, budget, fallback):
    ok = drift_type == "syntactic" and shadow and not budget and not fallback
    return AUTO_MERGE if ok else CONFIRM


class TruthTableTests(unittest.TestCase):
    def test_all_combinations(self):
        for drift, shadow, budget, fallback in itertools.product(DRIFT_TYPES, BOOLS, BOOLS, BOOLS):
            with self.subTest(drift=drift, shadow=shadow, budget=budget, fallback=fallback):
                route, reason = decide(drift, shadow, budget, fallback)
                self.assertEqual(route, expected(drift, shadow, budget, fallback))
                self.assertTrue(reason)

    def test_only_one_combination_auto_merges(self):
        routes = [
            decide(d, s, b, f).route
            for d, s, b, f in itertools.product(DRIFT_TYPES, BOOLS, BOOLS, BOOLS)
        ]
        self.assertEqual(routes.count(AUTO_MERGE), 1)
        self.assertEqual(decide("syntactic", True, False, False).route, AUTO_MERGE)


class InvariantTests(unittest.TestCase):
    def test_semantic_is_never_auto_merge(self):
        values = (True, False, None, 0, 1, "yes", "")
        for shadow, budget, fallback in itertools.product(values, repeat=3):
            with self.subTest(shadow=shadow, budget=budget, fallback=fallback):
                self.assertEqual(decide("semantic", shadow, budget, fallback).route, CONFIRM)

    def test_semantic_with_every_favourable_input_still_confirms(self):
        route, reason = decide("semantic", True, False, False)
        self.assertEqual(route, CONFIRM)
        self.assertIn("semantic", reason)

    def test_fails_closed_on_unknown_or_missing_inputs(self):
        self.assertEqual(decide("typo", True, False, False).route, CONFIRM)
        self.assertEqual(decide(None, True, False, False).route, CONFIRM)
        self.assertEqual(decide("syntactic", None, False, False).route, CONFIRM)
        self.assertEqual(decide("syntactic", True, None, False).route, CONFIRM)
        self.assertEqual(decide("syntactic", True, False, None).route, CONFIRM)
        self.assertEqual(decide("syntactic", 1, False, False).route, CONFIRM)

    def test_reasons_name_the_failing_condition(self):
        self.assertIn("shadow", decide("syntactic", False, False, False).reason)
        self.assertIn("budget", decide("syntactic", True, True, False).reason)
        self.assertIn("live model", decide("syntactic", True, False, True).reason)

    def test_decision_unpacks_as_tuple(self):
        route, reason = decide("syntactic", True, False, False)
        self.assertEqual((route, reason), tuple(decide("syntactic", True, False, False)))


if __name__ == "__main__":
    unittest.main()
