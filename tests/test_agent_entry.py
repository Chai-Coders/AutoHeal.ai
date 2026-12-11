import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from tests.agent_stubs import import_agent

aegis_agent = import_agent()
import aegis_db  # noqa: E402

PAYLOAD = {"user_id": 1, "amount": 99.0}


class FakeGraph:
    def __init__(self, status="success", fallback=False, t_llm=0.0):
        self.final = {
            "verification_status": status,
            "healed_payload": {"healed": True},
            "current_error": "dry run rejected",
            "llm_is_fallback": fallback,
            "t_llm": t_llm,
        }
        self.state = None

    def invoke(self, state):
        self.state = state
        return self.final


class AgentTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {"AUTOHEAL_DB_PATH": os.path.join(self._tmp.name, "a.db")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def run_agent(self, drift_type, graph, observation=None):
        with mock.patch.object(aegis_agent, "build_aegis_graph", return_value=graph), \
             mock.patch.object(aegis_agent.httpx, "post") as post:
            post.return_value.json.return_value = {"status": "success"}
            result = aegis_agent.heal_and_retry(
                PAYLOAD, "err", "http://v/pay", drift_type=drift_type, observation=observation)
            return result, post

    def incident(self):
        return aegis_db.get_all_incidents()[0]


class GateRoutingTests(AgentTestCase):
    def test_syntactic_live_verified_in_budget_auto_merges_and_replays(self):
        result, post = self.run_agent("syntactic", FakeGraph(), observation={"budget_exceeded": False})
        post.assert_called_once()
        self.assertEqual(result, {"status": "success"})
        self.assertEqual(self.incident()["route"], "auto_merge")
        self.assertEqual(self.incident()["drift_type"], "syntactic")

    def test_syntactic_without_observation_defaults_to_within_budget(self):
        _, post = self.run_agent("syntactic", FakeGraph())
        post.assert_called_once()

    def test_semantic_is_confirm_and_never_replayed_live(self):
        result, post = self.run_agent("semantic", FakeGraph(), observation={"budget_exceeded": False})
        post.assert_not_called()
        self.assertEqual(result["status"], "pending_human_approval")
        self.assertEqual(result["route"], "confirm")
        self.assertEqual(result["drift_type"], "semantic")
        self.assertEqual(result["healed_payload"], {"healed": True})
        row = self.incident()
        self.assertEqual((row["route"], row["drift_type"]), ("confirm", "semantic"))
        self.assertIn("semantic", row["route_reason"])

    def test_fallback_patch_is_confirm_and_not_replayed(self):
        result, post = self.run_agent("syntactic", FakeGraph(fallback=True))
        post.assert_not_called()
        self.assertEqual(result["status"], "pending_human_approval")
        self.assertIn("live model", result["reason"])

    def test_budget_exceeded_is_confirm_and_not_replayed(self):
        result, post = self.run_agent("syntactic", FakeGraph(), observation={"budget_exceeded": True})
        post.assert_not_called()
        self.assertIn("budget", result["reason"])

    def test_unknown_drift_type_is_never_replayed(self):
        result, post = self.run_agent("whatever", FakeGraph())
        post.assert_not_called()
        self.assertEqual(result["route"], "confirm")

    def test_failed_verification_raises_and_marks_incident_failed(self):
        with self.assertRaises(Exception) as ctx:
            self.run_agent("syntactic", FakeGraph(status="failed"))
        self.assertIn("dry run rejected", str(ctx.exception))
        self.assertEqual(self.incident()["status"], "failed")
        self.assertIsNone(self.incident()["route"])

    def test_initial_state_carries_the_tag_and_observation(self):
        graph = FakeGraph()
        obs = {"response": {"amount_charged": 9900.0}, "budget_exceeded": False}
        self.run_agent("semantic", graph, observation=obs)
        self.assertEqual(graph.state["drift_type"], "semantic")
        self.assertEqual(graph.state["observation"], obs)
        self.assertFalse(graph.state["llm_is_fallback"])
        self.assertEqual(graph.state["t_llm"], 0.0)


class LatencyTests(AgentTestCase):
    def run_timed(self, graph, clock):
        out = io.StringIO()
        with mock.patch.object(aegis_agent.time, "perf_counter", side_effect=clock), \
             contextlib.redirect_stdout(out):
            try:
                self.run_agent("syntactic", graph)
            except Exception:
                pass
        return out.getvalue()

    def test_total_llm_and_middleware_are_logged_to_the_db_and_console(self):
        console = self.run_timed(FakeGraph(t_llm=8.5), [100.0, 109.812])
        row = self.incident()
        self.assertAlmostEqual(row["t_total_s"], 9.812)
        self.assertAlmostEqual(row["t_llm_s"], 8.5)
        self.assertIn("T_total=9.812s", console)
        self.assertIn("T_LLM=8.500s", console)
        self.assertIn("T_middleware=1.312s", console)

    def test_latency_is_recorded_for_failed_runs_too(self):
        self.run_timed(FakeGraph(status="failed", t_llm=2.0), [10.0, 14.0])
        row = self.incident()
        self.assertEqual(row["status"], "failed")
        self.assertAlmostEqual(row["t_total_s"], 4.0)

    def test_record_latency_without_an_incident_does_not_touch_the_db(self):
        with mock.patch.object(aegis_agent.time, "perf_counter", return_value=5.0), \
             contextlib.redirect_stdout(io.StringIO()):
            latency = aegis_agent.record_latency(None, 1.0, {"t_llm": 1.5})
        self.assertEqual(latency, {"t_total_s": 4.0, "t_llm_s": 1.5, "t_middleware_s": 2.5})
        self.assertEqual(aegis_db.get_all_incidents(), [])

    def test_middleware_time_never_goes_negative(self):
        with mock.patch.object(aegis_agent.time, "perf_counter", return_value=2.0), \
             contextlib.redirect_stdout(io.StringIO()):
            latency = aegis_agent.record_latency(None, 1.0, {"t_llm": 5.0})
        self.assertEqual(latency["t_middleware_s"], 0.0)


class TemperatureTests(unittest.TestCase):
    def test_llm_is_built_with_zero_temperature(self):
        with mock.patch.object(aegis_agent, "ChatGoogleGenerativeAI") as llm_cls:
            aegis_agent.AegisLangGraph()
        self.assertEqual(llm_cls.call_args.kwargs["temperature"], 0)
        self.assertEqual(aegis_agent.LLM_TEMPERATURE, 0)


class FakePrompt:
    def __or__(self, llm):
        return llm


class FakeChatPromptTemplate:
    messages = None

    @classmethod
    def from_messages(cls, messages):
        cls.messages = messages
        return FakePrompt()


class FakeLLM:
    def __init__(self, error=None):
        self.error = error
        self.inputs = []

    def invoke(self, inputs):
        self.inputs.append(inputs)
        if self.error:
            raise self.error
        return aegis_agent.AgentPatchResponse(
            reasoning="amount is 100x", old_schema="{}", new_schema="{}",
            old_code="def format_payload(data):\n    return data",
            new_code="def transform_payload(data):\n    return data",
        )


class DiagnoseNodeTests(AgentTestCase):
    def node(self, llm):
        node = aegis_agent.AegisLangGraph()
        node.structured_llm = llm
        return node

    def state(self, **extra):
        base = {
            "original_payload": PAYLOAD, "current_error": "err", "target_url": "u", "retry_count": 0,
            "vendor_docs": None, "incident_id": None, "t_llm": 0.0, "llm_is_fallback": False,
        }
        base.update(extra)
        return base

    def diagnose(self, llm, **extra):
        with mock.patch.object(aegis_agent, "ChatPromptTemplate", FakeChatPromptTemplate):
            return self.node(llm).node_diagnose_and_generate(self.state(**extra))

    def test_semantic_state_uses_the_semantic_prompt(self):
        llm = FakeLLM()
        self.diagnose(llm, drift_type="semantic", observation={"response": {"amount_charged": 9900.0}})
        system = dict(FakeChatPromptTemplate.messages)["system"]
        self.assertIn("scale", system)
        self.assertEqual(system, aegis_agent.SEMANTIC_SYSTEM_PROMPT)
        self.assertIn("9900.0", llm.inputs[0]["observation"])

    def test_syntactic_and_untagged_states_use_the_original_prompt(self):
        for extra in ({"drift_type": "syntactic"}, {}):
            self.diagnose(FakeLLM(), **extra)
            self.assertEqual(
                dict(FakeChatPromptTemplate.messages)["system"], aegis_agent.SYNTACTIC_SYSTEM_PROMPT)

    def test_live_call_is_not_flagged_and_time_is_accumulated(self):
        out = self.diagnose(FakeLLM(), drift_type="syntactic", t_llm=1.0)
        self.assertFalse(out["llm_is_fallback"])
        self.assertGreaterEqual(out["t_llm"], 1.0)

    def with_env(self, **kw):
        p = mock.patch.dict(os.environ, kw)
        p.start()
        self.addCleanup(p.stop)

    def test_bad_key_fails_loudly_when_the_flag_is_off(self):
        self.with_env(AUTOHEAL_DEMO_FALLBACK="")
        for error in ("401 UNAUTHENTICATED", "API key invalid: UNAUTHENTICATED"):
            with self.assertRaises(RuntimeError) as ctx:
                self.diagnose(FakeLLM(error=Exception(error)), drift_type="syntactic")
            self.assertIn("AUTOHEAL_DEMO_FALLBACK=1", str(ctx.exception))

    def test_only_the_literal_value_1_enables_the_fallback(self):
        for value in ("0", "true", "yes", "on"):
            self.with_env(AUTOHEAL_DEMO_FALLBACK=value)
            with self.assertRaises(RuntimeError):
                self.diagnose(FakeLLM(error=Exception("401")), drift_type="syntactic")

    def test_bad_key_with_the_flag_on_uses_the_fallback_and_routes_to_confirm(self):
        self.with_env(AUTOHEAL_DEMO_FALLBACK="1")
        out = self.diagnose(FakeLLM(error=Exception("401 UNAUTHENTICATED")), drift_type="syntactic")
        self.assertTrue(out["llm_is_fallback"])
        self.assertIn("transform_payload", out["new_code"])
        decision = aegis_agent.apply_gate(
            None, "syntactic", {"budget_exceeded": False}, {"verification_status": "success", **out})
        self.assertEqual(decision.route, "confirm")
        self.assertIn("live model", decision.reason)

    def test_fallback_flags_the_incident_in_the_audit_log(self):
        self.with_env(AUTOHEAL_DEMO_FALLBACK="1")
        iid = aegis_db.create_incident("u", PAYLOAD, "e")
        self.diagnose(FakeLLM(error=Exception("401")), drift_type="syntactic", incident_id=iid)
        self.assertEqual(aegis_db.get_incident_detail(iid)["incident"]["llm_is_fallback"], 1)
        steps = aegis_db.get_incident_detail(iid)["steps"]
        self.assertTrue(steps[-1]["reasoning"].startswith("[DEMO FALLBACK]"))

    def test_live_call_leaves_the_incident_unflagged(self):
        iid = aegis_db.create_incident("u", PAYLOAD, "e")
        self.diagnose(FakeLLM(), drift_type="syntactic", incident_id=iid)
        self.assertIsNone(aegis_db.get_incident_detail(iid)["incident"]["llm_is_fallback"])

    def test_fallback_is_never_used_for_semantic_drift_even_with_the_flag_on(self):
        self.with_env(AUTOHEAL_DEMO_FALLBACK="1")
        with self.assertRaises(RuntimeError):
            self.diagnose(FakeLLM(error=Exception("401 UNAUTHENTICATED")), drift_type="semantic")

    def test_other_errors_are_not_treated_as_a_bad_key(self):
        self.with_env(AUTOHEAL_DEMO_FALLBACK="1")
        with self.assertRaises(Exception) as ctx:
            self.diagnose(FakeLLM(error=ValueError("boom")), drift_type="syntactic")
        self.assertNotIn("DEMO", str(ctx.exception))

    def test_fallback_flag_is_sticky(self):
        out = self.diagnose(FakeLLM(), drift_type="syntactic", llm_is_fallback=True)
        self.assertTrue(out["llm_is_fallback"])


class SandboxNodeTests(AgentTestCase):
    def run_node(self, code):
        node = aegis_agent.AegisLangGraph()
        state = {"generated_code": code, "original_payload": PAYLOAD, "incident_id": None, "retry_count": 0}
        return node.node_sandbox_execution(state)

    def test_normal_transform_passes_through_node_2(self):
        out = self.run_node("def transform_payload(data):\n    import uuid\n"
                            "    return {'transaction': {'user_uuid': str(uuid.uuid5(uuid.NAMESPACE_DNS, 'x')),"
                            " 'total_amount': data['amount']}}\n")
        self.assertIsNone(out["current_error"])
        self.assertEqual(out["healed_payload"]["transaction"]["total_amount"], 99.0)

    def test_malicious_code_becomes_a_retry_error_not_an_escape(self):
        for code in ("import os\ndef transform_payload(data):\n    return data\n",
                     "def transform_payload(data):\n    return {'x': ().__class__.__mro__}\n",
                     "def transform_payload(data):\n    open('/etc/passwd')\n    return data\n"):
            out = self.run_node(code)
            self.assertIsNone(out["healed_payload"])
            self.assertIn("Sandbox Code Execution Error", out["current_error"])


class PolicyFlagTests(unittest.TestCase):
    def test_policy_reports_the_fallback_flag(self):
        import policy
        with mock.patch.dict(os.environ, {"AUTOHEAL_DEMO_FALLBACK": "1"}):
            self.assertTrue(policy.current_policy()["agent"]["demo_fallback_enabled"])
        with mock.patch.dict(os.environ, {"AUTOHEAL_DEMO_FALLBACK": ""}):
            self.assertFalse(policy.current_policy()["agent"]["demo_fallback_enabled"])


class PromptTests(unittest.TestCase):
    def test_semantic_prompt_asks_for_factor_and_unchanged_structure(self):
        system = dict(aegis_agent.build_prompt_messages("semantic"))["system"]
        self.assertIn("scale", system)
        self.assertIn("Do not change the structure", system)

    def test_prompts_have_no_template_braces_in_the_system_text(self):
        for drift in ("syntactic", "semantic"):
            self.assertNotIn("{", dict(aegis_agent.build_prompt_messages(drift))["system"])


if __name__ == "__main__":
    unittest.main()
