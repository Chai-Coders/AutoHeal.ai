import json
import os
import tempfile
import unittest
from unittest import mock

from tests.agent_stubs import import_agent

import_agent()

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import aegis_db  # noqa: E402
import product_backend  # noqa: E402
import server  # noqa: E402
from tier1_monitor import Tier1Monitor  # noqa: E402

URL = product_backend.TARGET_URL


def vendor_400():
    return httpx.Response(400, json={"detail": "nested transaction required"}, request=httpx.Request("POST", URL))


def vendor_200(amount):
    body = {"status": "success", "transaction_id": "t", "amount_charged": amount}
    return httpx.Response(200, json=body, request=httpx.Request("POST", URL))


class FakeGraph:
    def __init__(self, verify="success", fallback=False):
        self.verify, self.fallback = verify, fallback
        self.initial = None

    def stream(self, state):
        self.initial = state
        yield {"fetch_docs": {"vendor_docs": "docs"}}
        yield {"diagnose": {"new_code": "def transform_payload(d): return d", "old_schema": "{}",
                            "new_schema": "{}", "old_code": "x", "llm_is_fallback": self.fallback}}
        yield {"sandbox": {"healed_payload": {"healed": True}, "current_error": None}}
        yield {"verify": {"verification_status": self.verify}}


class StreamTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        env = mock.patch.dict(os.environ, {"AUTOHEAL_DB_PATH": os.path.join(self._tmp.name, "a.db")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._tmp.cleanup)
        for patcher in (
            mock.patch.object(server, "PACE", 0),
            mock.patch.object(product_backend, "_monitor", Tier1Monitor(k=5, h=50, mu0=100)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(server.app)

    def run_stream(self, scenario, vendor, graph=None):
        graph = graph or FakeGraph()
        post = mock.Mock(side_effect=vendor if isinstance(vendor, Exception) else None,
                         return_value=None if isinstance(vendor, Exception) else vendor)
        with mock.patch.object(server.httpx, "post", post), \
             mock.patch.object(server, "build_aegis_graph", return_value=graph) as build:
            resp = self.client.get(f"/api/checkout-stream?scenario={scenario}")
        events = [json.loads(chunk[6:]) for chunk in resp.text.split("\n\n") if chunk.startswith("data: ")]
        return events, graph, post, build

    @staticmethod
    def steps(events):
        return [e["step"] for e in events]

    @staticmethod
    def gate(events):
        return next(e for e in events if e["step"] == "gate")

    def incident(self):
        return aegis_db.get_all_incidents()[0]


class SyntacticRunTests(StreamTestCase):
    def test_real_400_runs_the_agent_and_emits_a_gate_event(self):
        events, graph, post, _ = self.run_stream("syntactic", vendor_400())
        steps = self.steps(events)
        self.assertEqual(steps[0], "system")
        for step in ("error", "aegis_init", "node_tool", "node_llm", "node_sandbox", "node_verify_success", "gate"):
            self.assertIn(step, steps)
        self.assertEqual(steps[-1], "done")
        self.assertNotIn("pending_approval", steps)
        gate = self.gate(events)
        self.assertEqual((gate["route"], gate["drift_type"]), ("auto_merge", "syntactic"))
        self.assertTrue(gate["reason"])
        self.assertEqual(graph.initial["drift_type"], "syntactic")
        self.assertEqual(graph.initial["current_error"], "nested transaction required")  # the vendor's real text
        row = self.incident()
        self.assertEqual((row["drift_type"], row["route"]), ("syntactic", "auto_merge"))

    def test_latency_is_logged_and_sent_in_the_done_event(self):
        events, *_ = self.run_stream("syntactic", vendor_400())
        row = self.incident()
        self.assertIsNotNone(row["t_total_s"])
        self.assertIsNotNone(row["t_llm_s"])
        latency = events[-1]["latency"]
        self.assertEqual(set(latency), {"t_total_s", "t_llm_s", "t_middleware_s"})
        self.assertAlmostEqual(latency["t_total_s"], row["t_total_s"])

    def test_the_payment_is_never_replayed(self):
        _, _, post, _ = self.run_stream("syntactic", vendor_400())
        self.assertEqual(post.call_count, 1)

    def test_fallback_patch_is_held(self):
        events, *_ = self.run_stream("syntactic", vendor_400(), FakeGraph(fallback=True))
        self.assertEqual(self.gate(events)["route"], "confirm")
        self.assertIn("pending_approval", self.steps(events))

    def test_failed_verification_has_no_gate_event(self):
        events, *_ = self.run_stream("syntactic", vendor_400(), FakeGraph(verify="failed"))
        self.assertNotIn("gate", self.steps(events))
        self.assertEqual(self.incident()["status"], "failed")


class SemanticRunTests(StreamTestCase):
    def test_100x_response_is_flagged_and_routed_to_confirm(self):
        events, graph, post, _ = self.run_stream("semantic", vendor_200(9900.0))
        gate = self.gate(events)
        self.assertEqual((gate["route"], gate["drift_type"]), ("confirm", "semantic"))
        self.assertIn("semantic", gate["reason"])
        self.assertIn("pending_approval", self.steps(events))
        self.assertEqual(graph.initial["drift_type"], "semantic")
        self.assertEqual(graph.initial["observation"]["response"]["amount_charged"], 9900.0)
        self.assertIn("9900", graph.initial["current_error"])
        row = self.incident()
        self.assertEqual((row["drift_type"], row["route"]), ("semantic", "confirm"))
        self.assertEqual(post.call_count, 1)

    def test_semantic_scenario_sends_a_valid_nested_payload(self):
        _, _, post, _ = self.run_stream("semantic", vendor_200(9900.0))
        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["transaction"]["total_amount"], 99.0)

    def test_normal_response_means_no_agent_run(self):
        events, _, _, build = self.run_stream("semantic", vendor_200(100.0))
        self.assertEqual(self.steps(events), ["system", "no_drift", "done"])
        build.assert_not_called()
        self.assertEqual(aegis_db.get_all_incidents(), [])


class VendorProblemTests(StreamTestCase):
    def test_unreachable_vendor(self):
        events, _, _, build = self.run_stream("syntactic", httpx.ConnectError("refused"))
        self.assertEqual(self.steps(events), ["system", "error", "done"])
        build.assert_not_called()

    def test_other_http_errors_do_not_start_the_agent(self):
        resp = httpx.Response(500, json={}, request=httpx.Request("POST", URL))
        events, _, _, build = self.run_stream("syntactic", resp)
        self.assertEqual(self.steps(events), ["system", "error", "done"])
        build.assert_not_called()


class PolicyEndpointTests(StreamTestCase):
    def test_policy_reflects_configuration(self):
        env = {"TIER1_K": "7", "TIER1_H": "60", "AUTOHEAL_AUTO_MERGE": "1", "AUTOHEAL_ROLLBACK_WINDOW_S": "120"}
        with mock.patch.dict(os.environ, env):
            policy = self.client.get("/api/policy").json()
        self.assertEqual((policy["tier1"]["k"], policy["tier1"]["h"]), (7.0, 60.0))
        self.assertTrue(policy["gitops"]["auto_merge_enabled"])
        self.assertEqual(policy["gitops"]["rollback_window_s"], 120.0)
        self.assertFalse(policy["gate"]["semantic_auto_merge"])

    def test_auto_merge_defaults_off(self):
        with mock.patch.dict(os.environ, {"AUTOHEAL_AUTO_MERGE": ""}):
            self.assertFalse(self.client.get("/api/policy").json()["gitops"]["auto_merge_enabled"])

    def test_policy_snapshot_is_stored_with_each_gate_decision(self):
        self.run_stream("syntactic", vendor_400())
        conn = aegis_db.get_connection()
        rows = conn.execute("SELECT incident_id, policy FROM policy_log").fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)
        self.assertIn("tier1", json.loads(rows[0]["policy"]))


if __name__ == "__main__":
    unittest.main()
