import json
import os
import tempfile
import unittest
from unittest import mock

from harness import run, scenarios, summary
from harness.vendor import VendorServer

import aegis_db


class FakeAgent:
    """ Stands in for the agent: records the call and writes the audit rows the real one would. """

    def __init__(self, route="auto_merge", result=None, fail=False):
        self.route, self.result, self.fail = route, result, fail
        self.calls = []

    def heal_and_retry(self, payload, error_msg, target_url, drift_type="syntactic", observation=None):
        self.calls.append(drift_type)
        iid = aegis_db.create_incident(target_url, payload, error_msg, drift_type=drift_type)
        aegis_db.log_route(iid, self.route, "test", drift_type)
        aegis_db.log_latency(iid, 9.0, 8.0)
        if self.fail:
            raise RuntimeError("boom")
        if self.result is not None:
            return self.result
        return {"status": "success"} if drift_type == "syntactic" else {"status": "pending_human_approval"}


class HarnessTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._vendor = VendorServer()
        cls.vendor = cls._vendor.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._vendor.__exit__(None, None, None)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        p = mock.patch.dict(os.environ, {"AUTOHEAL_DB_PATH": os.path.join(self._tmp.name, "a.db")})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)


class AdversarialTests(HarnessTestCase):
    def test_measured_steps_vs_closed_form(self):
        got = {d: scenarios.run_adversarial(self.vendor, d) for d in (1.5, 3.0, 6.0)}
        self.assertEqual([got[d]["detected_step"] for d in (1.5, 3.0, 6.0)], [12, 7, 5])
        self.assertEqual([got[d]["closed_form_step"] for d in (1.5, 3.0, 6.0)], [12, 8, 5])
        self.assertEqual([got[d]["matches_closed_form"] for d in (1.5, 3.0, 6.0)], [True, False, True])

    def test_delta_6_trajectory_is_3n2_minus_2n(self):
        trial = scenarios.run_adversarial(self.vendor, 6.0)
        self.assertEqual(len(trial["trajectory"]), 20)
        for n, value in enumerate(trial["trajectory"], start=1):
            self.assertAlmostEqual(value, 3 * n * n - 2 * n)

    def test_halt_route_and_overhead_are_recorded(self):
        trial = scenarios.run_adversarial(self.vendor, 6.0)
        self.assertTrue(trial["pipeline_halt_logged"] and trial["success"])
        self.assertEqual(trial["route"], "confirm")
        self.assertGreater(trial["overhead_ms_per_request"], 0)
        self.assertEqual(trial["local_cusum_step"], 5)

    def test_a_drift_that_never_trips_the_budget_is_reported_as_such(self):
        trial = scenarios.run_adversarial(self.vendor, 0.2)
        self.assertIsNone(trial["detected_step"])
        self.assertFalse(trial["success"])

    def test_vendor_is_reset_between_trials(self):
        scenarios.run_adversarial(self.vendor, 6.0)
        first = scenarios.run_adversarial(self.vendor, 6.0)
        self.assertEqual(first["trajectory"][0], 1.0)   # counter started again at 1


class AgentScenarioTests(HarnessTestCase):
    def test_expected_detection_boundary(self):
        self.assertTrue(scenarios.expected_semantic_detection(100))
        self.assertTrue(scenarios.expected_semantic_detection(2))
        self.assertFalse(scenarios.expected_semantic_detection(1.1))

    def test_syntactic_success(self):
        agent = FakeAgent()
        trial = scenarios.run_syntactic(self.vendor, agent)
        self.assertTrue(trial["success"])
        self.assertEqual(agent.calls, ["syntactic"])
        self.assertEqual(trial["route"], "auto_merge")
        self.assertAlmostEqual(trial["t_middleware_s"], 1.0)

    def test_syntactic_failure_is_reported_not_raised(self):
        trial = scenarios.run_syntactic(self.vendor, FakeAgent(fail=True))
        self.assertFalse(trial["success"])

    def test_semantic_100x_is_detected_and_held(self):
        agent = FakeAgent(route="confirm")
        trial = scenarios.run_semantic(self.vendor, agent, 100.0)
        self.assertTrue(trial["success"] and trial["detected"] and trial["held_for_approval"])
        self.assertEqual(trial["amount_charged"], 9900.0)
        self.assertEqual(agent.calls, ["semantic"])

    def test_semantic_not_held_is_a_failure(self):
        trial = scenarios.run_semantic(self.vendor, FakeAgent(route="auto_merge", result={"status": "success"}), 100.0)
        self.assertFalse(trial["success"])

    def test_subtle_scale_is_not_detected_and_that_is_the_expected_outcome(self):
        agent = FakeAgent()
        trial = scenarios.run_semantic(self.vendor, agent, 1.1)
        self.assertFalse(trial["detected"])
        self.assertTrue(trial["success"])
        self.assertEqual(agent.calls, [])


class RunTests(HarnessTestCase):
    def test_execute_runs_every_scenario_n_times(self):
        results = run.execute(["syntactic", "semantic", "adversarial"], 2, FakeAgent(route="auto_merge"), self.vendor)
        self.assertEqual(sorted(results), sorted(
            ["syntactic", "semantic x100", "semantic x2", "semantic x1.1",
             "adversarial +1.5", "adversarial +3", "adversarial +6"]))
        self.assertTrue(all(len(v) == 2 for v in results.values()))
        self.assertEqual([t["trial"] for t in results["syntactic"]], [1, 2])

    def test_main_writes_raw_json_and_summary_without_an_api_key(self):
        with tempfile.TemporaryDirectory() as out, mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}):
            run.main(["--scenarios", "adversarial", "--trials", "2", "--out", out])
            names = os.listdir(out)
            self.assertIn("summary.md", names)
            self.assertIn("results.json", names)
            self.assertEqual(len([n for n in names if n.startswith("adversarial_plus6_")]), 2)
            with open(os.path.join(out, "adversarial_plus6_01.json")) as f:
                self.assertEqual(json.load(f)["detected_step"], 5)
            text = open(os.path.join(out, "summary.md")).read()
            self.assertIn("Closed-form step", text)
            self.assertNotIn("Latency and gate route", text)

    def test_main_uses_a_throwaway_audit_db(self):
        real = os.environ["AUTOHEAL_DB_PATH"]
        with tempfile.TemporaryDirectory() as out:
            run.main(["--scenarios", "adversarial", "--trials", "1", "--out", out])
            self.assertNotEqual(os.environ["AUTOHEAL_DB_PATH"], real)

    def test_main_refuses_to_run_model_scenarios_without_a_key(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": ""}), self.assertRaises(SystemExit):
            run.main(["--scenarios", "syntactic", "--trials", "1"])

    def test_main_rejects_unknown_scenarios(self):
        with self.assertRaises(SystemExit):
            run.main(["--scenarios", "nope"])

    def test_demo_fallback_is_switched_off_for_harness_runs(self):
        with tempfile.TemporaryDirectory() as out, mock.patch.dict(os.environ, {"AUTOHEAL_DEMO_FALLBACK": "1"}):
            run.main(["--scenarios", "adversarial", "--trials", "1", "--out", out])
            self.assertNotIn("AUTOHEAL_DEMO_FALLBACK", os.environ)


class SummaryTests(unittest.TestCase):
    def results(self):
        return {
            "syntactic": [{"success": True, "t_total_s": 10.0, "t_llm_s": 8.0, "t_middleware_s": 2.0, "route": "auto_merge"},
                          {"success": False, "t_total_s": 12.0, "t_llm_s": 9.0, "t_middleware_s": 3.0, "route": "confirm"}],
            "adversarial +3": [{"delta": 3.0, "detected_step": 7, "local_cusum_step": 7, "closed_form_step": 8,
                                "matches_closed_form": False, "overhead_ms_per_request": 0.02}],
        }

    def test_success_rate_spread_and_route_counts(self):
        text = summary.build_summary(self.results(), 2, stub_llm=False)
        self.assertIn("1/2", text)
        self.assertIn("11.000 +/- 1.000 (min 10.000, max 12.000)", text)
        self.assertIn("auto_merge x1, confirm x1", text)

    def test_disagreement_with_the_closed_form_is_flagged(self):
        text = summary.build_summary(self.results(), 2, stub_llm=False)
        self.assertIn("| 3.0 | 1 | 7 | 8 | NO | 7 |", text)

    def test_stub_runs_are_labelled_as_not_a_measurement(self):
        self.assertIn("not a measurement", summary.build_summary(self.results(), 2, stub_llm=True))
        self.assertNotIn("not a measurement", summary.build_summary(self.results(), 2, stub_llm=False))

    def test_missing_values_render_as_na(self):
        self.assertEqual(summary._spread([None, None]), "n/a")


def _has_llm_stack():
    try:
        import langgraph  # noqa: F401
        import langchain_core  # noqa: F401
        import langchain_google_genai  # noqa: F401
        return True
    except ImportError:
        return False


@unittest.skipUnless(_has_llm_stack(), "needs the LLM stack (pip install -r requirements.txt)")
class RealGraphWithStubLlmTests(unittest.TestCase):
    """ The whole path: real mock vendor, real monitor, real LangGraph agent, stub model. """

    def test_all_scenarios_pass_end_to_end(self):
        import sys
        # other tests cache a stubbed aegis_agent; load the real one for this test, then put the cache back
        cached = sys.modules.pop("aegis_agent", None)
        try:
            with tempfile.TemporaryDirectory() as out, mock.patch.dict(os.environ, {"AUTOHEAL_DB_PATH": ""}):
                run.main(["--stub-llm", "--trials", "1", "--out", out])
                results = json.load(open(os.path.join(out, "results.json")))
        finally:
            sys.modules.pop("aegis_agent", None)
            if cached is not None:
                sys.modules["aegis_agent"] = cached
        for label, trials in results.items():
            self.assertTrue(all(t["success"] for t in trials), label)
        self.assertEqual(results["syntactic"][0]["route"], "auto_merge")
        self.assertEqual(results["semantic x100"][0]["route"], "confirm")
        self.assertFalse(results["semantic x1.1"][0]["detected"])


if __name__ == "__main__":
    unittest.main()
