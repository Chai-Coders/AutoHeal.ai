import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from tests.agent_stubs import import_agent

aegis_agent = import_agent()

from fastapi.testclient import TestClient  # noqa: E402

import aegis_db  # noqa: E402
import broker as broker_module  # noqa: E402
import gitops  # noqa: E402
import product_backend  # noqa: E402
import server  # noqa: E402
from broker import EventBroker  # noqa: E402
from tests.test_server_stream import FakeGraph, vendor_200, vendor_400  # noqa: E402
from tier1_monitor import Tier1Monitor  # noqa: E402

A = {"X-Tenant-ID": "acme"}
B = {"X-Tenant-ID": "globex"}


class BrokerTests(unittest.TestCase):
    def test_events_reach_only_the_tenants_own_subscribers(self):
        b = EventBroker()
        qa, qb, qa2 = b.subscribe("a"), b.subscribe("b"), b.subscribe("a")
        self.assertEqual(b.publish("a", {"n": 1}), 2)
        self.assertEqual((qa.get_nowait(), qa2.get_nowait()), ({"n": 1}, {"n": 1}))
        self.assertTrue(qb.empty())

    def test_publishing_to_a_tenant_with_no_subscribers_is_a_noop(self):
        b = EventBroker()
        b.subscribe("a")
        self.assertEqual(b.publish("nobody", {"n": 1}), 0)

    def test_unsubscribe_stops_delivery_and_cleans_up(self):
        b = EventBroker()
        q = b.subscribe("a")
        b.unsubscribe("a", q)
        self.assertEqual(b.subscriber_count("a"), 0)
        self.assertEqual(b.publish("a", {"n": 1}), 0)
        b.unsubscribe("a", q)    # twice is harmless

    def test_a_slow_subscriber_loses_its_oldest_events_and_never_blocks_the_publisher(self):
        b = EventBroker(queue_size=3)
        q = b.subscribe("a")
        for n in range(10):
            b.publish("a", {"n": n})
        self.assertEqual([q.get_nowait()["n"] for _ in range(3)], [7, 8, 9])

    def test_a_slow_subscriber_does_not_affect_another(self):
        b = EventBroker(queue_size=2)
        slow, other = b.subscribe("a"), b.subscribe("b")
        for n in range(5):
            b.publish("a", {"n": n})
        b.publish("b", {"n": 99})
        self.assertEqual(other.get_nowait(), {"n": 99})
        self.assertEqual(slow.qsize(), 2)


class TenantTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        env = mock.patch.dict(os.environ, {"AUTOHEAL_DB_PATH": os.path.join(self._tmp.name, "a.db")})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._tmp.cleanup)
        for patcher in (
            mock.patch.object(server, "PACE", 0),
            mock.patch.object(product_backend, "_monitor", Tier1Monitor(k=5, h=50, mu0=100)),
            mock.patch.object(product_backend, "_monitors", {}),
            mock.patch.object(broker_module, "broker", EventBroker()),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        server.broker.broker = broker_module.broker
        self.client = TestClient(server.app)

    def run_stream(self, scenario, vendor, headers=None, params=""):
        post = mock.Mock(return_value=vendor)
        with mock.patch.object(server.httpx, "post", post), \
             mock.patch.object(server, "build_aegis_graph", return_value=FakeGraph()):
            resp = self.client.get(f"/api/checkout-stream?scenario={scenario}{params}", headers=headers or {})
        return [json.loads(c[6:]) for c in resp.text.split("\n\n") if c.startswith("data: ")]


class TenantResolutionTests(TenantTestCase):
    def test_header_query_and_default(self):
        self.run_stream("syntactic", vendor_400(), headers=A)
        self.run_stream("syntactic", vendor_400(), params="&tenant=globex")
        self.run_stream("syntactic", vendor_400())
        counts = {name: len(self.client.get("/api/incidents", headers=h).json())
                  for name, h in (("acme", A), ("globex", B), ("default", {}))}
        self.assertEqual(counts, {"acme": 1, "globex": 1, "default": 1})

    def test_the_header_wins_over_the_query(self):
        self.run_stream("syntactic", vendor_400(), headers=A, params="&tenant=globex")
        self.assertEqual(len(self.client.get("/api/incidents", headers=A).json()), 1)
        self.assertEqual(self.client.get("/api/incidents", headers=B).json(), [])

    def test_invalid_tenant_ids_are_rejected(self):
        for bad in ("a b", "../etc", "x" * 65, "a;b", "a/b", "a.b"):
            self.assertEqual(self.client.get("/api/state", params={"tenant": bad}).status_code, 400, bad)
            self.assertEqual(self.client.get("/api/state", headers={"X-Tenant-ID": bad}).status_code, 400, bad)

    def test_valid_ids_are_accepted(self):
        for ok in ("a", "acme-1", "Tenant_2", "x" * 64):
            self.assertEqual(self.client.get("/api/state", headers={"X-Tenant-ID": ok}).status_code, 200, ok)

    def test_the_stream_endpoint_also_rejects_a_bad_tenant(self):
        self.assertEqual(self.client.get("/api/checkout-stream?tenant=bad%20id").status_code, 400)


class DbScopingTests(TenantTestCase):
    def test_incidents_are_filtered_by_tenant(self):
        a = aegis_db.create_incident("u", {}, "e", tenant="acme")
        b = aegis_db.create_incident("u", {}, "e", tenant="globex")
        d = aegis_db.create_incident("u", {}, "e")
        self.assertEqual([r["id"] for r in aegis_db.get_all_incidents(tenant="acme")], [a])
        self.assertEqual([r["id"] for r in aegis_db.get_all_incidents(tenant="globex")], [b])
        self.assertEqual([r["id"] for r in aegis_db.get_all_incidents(tenant="default")], [d])
        self.assertEqual(len(aegis_db.get_all_incidents()), 3)           # no tenant: all (internal tools)

    def test_an_old_row_without_a_tenant_belongs_to_default(self):
        iid = aegis_db.create_incident("u", {}, "e", tenant="acme")
        conn = sqlite3.connect(os.environ["AUTOHEAL_DB_PATH"])
        conn.execute("UPDATE incidents SET tenant = NULL WHERE id = ?", (iid,))
        conn.commit()
        conn.close()
        self.assertEqual(len(aegis_db.get_all_incidents(tenant="default")), 1)
        self.assertEqual(aegis_db.get_all_incidents(tenant="acme"), [])
        self.assertIsNotNone(aegis_db.get_incident_detail(iid, tenant="default"))

    def test_incident_detail_is_not_readable_across_tenants(self):
        iid = aegis_db.create_incident("u", {}, "e", tenant="acme")
        self.assertIsNotNone(aegis_db.get_incident_detail(iid, tenant="acme"))
        self.assertIsNone(aegis_db.get_incident_detail(iid, tenant="globex"))
        self.assertIsNotNone(aegis_db.get_incident_detail(iid))          # unscoped internal use

    def healed(self, tenant, route="confirm"):
        iid = aegis_db.create_incident("u", {}, "e", tenant=tenant)
        aegis_db.log_route(iid, route, "r")
        aegis_db.update_incident_status(iid, "healed")
        return iid

    def test_pending_approvals_are_per_tenant(self):
        a, b = self.healed("acme"), self.healed("globex")
        self.assertEqual([r["id"] for r in aegis_db.get_pending_approvals(tenant="acme")], [a])
        self.assertEqual([r["id"] for r in aegis_db.get_pending_approvals(tenant="globex")], [b])

    def test_rollback_candidates_and_pr_lookup_are_per_tenant(self):
        a = self.healed("acme", "auto_merge")
        aegis_db.log_pr(a, "b", "f", "u", "auto_merged", pr_number=7, rollback_deadline=1.0)
        self.assertEqual([r["pr_number"] for r in aegis_db.get_rollback_candidates(tenant="acme")], [7])
        self.assertEqual(aegis_db.get_rollback_candidates(tenant="globex"), [])
        self.assertIsNotNone(aegis_db.get_pr_by_number(7, tenant="acme"))
        self.assertIsNone(aegis_db.get_pr_by_number(7, tenant="globex"))
        self.assertIsNotNone(aegis_db.get_pr_by_number(7))

    def test_gitops_rollback_refuses_another_tenants_pr_before_touching_github(self):
        a = self.healed("acme", "auto_merge")
        aegis_db.log_pr(a, "b", "f", "u", "auto_merged", pr_number=7, rollback_deadline=10**12)
        github = mock.Mock()
        ops = gitops.GitOps(token="t", repo_name="o/r", client_factory=github)
        with self.assertRaises(gitops.RollbackRefused) as ctx:
            ops.rollback(7, tenant="globex")
        self.assertIn("not known", str(ctx.exception))            # the same answer as for an unknown PR
        github.assert_not_called()


class ServerIsolationTests(TenantTestCase):
    def test_a_run_by_one_tenant_is_invisible_to_another(self):
        self.run_stream("syntactic", vendor_400(), headers=A)
        acme = self.client.get("/api/incidents", headers=A).json()
        self.assertEqual(len(acme), 1)
        self.assertEqual(acme[0]["tenant"], "acme")
        self.assertEqual(self.client.get("/api/incidents", headers=B).json(), [])
        self.assertEqual(self.client.get("/api/incidents").json(), [])
        iid = acme[0]["id"]
        self.assertEqual(self.client.get(f"/api/incidents/{iid}", headers=A).status_code, 200)
        self.assertEqual(self.client.get(f"/api/incidents/{iid}", headers=B).status_code, 404)

    def test_pending_approvals_are_not_shared(self):
        self.run_stream("semantic", vendor_200(9900.0), headers=A)
        for incident in aegis_db.get_all_incidents(tenant="acme"):
            aegis_db.update_incident_status(incident["id"], "healed")      # the real verify node does this
        self.assertEqual(len(self.client.get("/api/state", headers=A).json()["pending"]), 1)
        self.assertEqual(self.client.get("/api/state", headers=B).json()["pending"], [])

    def test_each_tenant_has_its_own_budget(self):
        self.run_stream("semantic", vendor_200(9900.0), headers=A)
        self.assertTrue(self.client.get("/api/state", headers=A).json()["budget"]["exceeded"])
        self.assertFalse(self.client.get("/api/state", headers=B).json()["budget"]["exceeded"])
        self.assertFalse(self.client.get("/api/state").json()["budget"]["exceeded"])

    def test_confirming_one_tenants_baseline_does_not_touch_anothers(self):
        self.run_stream("semantic", vendor_200(9900.0), headers=A)
        self.run_stream("semantic", vendor_200(9900.0), headers=B)
        self.assertFalse(self.client.post("/api/confirm-baseline", headers=B).json()["exceeded"])
        self.assertTrue(self.client.get("/api/state", headers=A).json()["budget"]["exceeded"])
        self.assertFalse(self.client.get("/api/state", headers=B).json()["budget"]["exceeded"])

    def test_rollback_of_another_tenants_pr_is_refused(self):
        iid = aegis_db.create_incident("u", {}, "e", tenant="acme")
        aegis_db.log_pr(iid, "b", "f", "u", "auto_merged", pr_number=7, rollback_deadline=10**12)
        self.assertEqual(self.client.post("/api/rollback/7", headers=B).status_code, 409)
        with mock.patch.object(gitops.GitOps, "rollback",
                               return_value=gitops.PRResult(gitops.ROLLBACK_OPENED, 9, "u", "b")) as rb:
            self.assertEqual(self.client.post("/api/rollback/7", headers=A).status_code, 200)
        rb.assert_called_once_with(7, tenant="acme")

    def test_rollback_candidates_are_not_shared(self):
        iid = aegis_db.create_incident("u", {}, "e", tenant="acme")
        aegis_db.log_pr(iid, "b", "f", "u", "auto_merged", pr_number=7, rollback_deadline=10**12)
        self.assertEqual(len(self.client.get("/api/state", headers=A).json()["rollback"]), 1)
        self.assertEqual(self.client.get("/api/state", headers=B).json()["rollback"], [])

    def test_approve_pr_uses_the_callers_latest_incident(self):
        a = aegis_db.create_incident("u", {}, "e", drift_type="semantic", tenant="acme")
        result = gitops.PRResult(gitops.OPENED, 5, "u", "b")
        with mock.patch.object(gitops.GitOps, "open_fix_pr", return_value=result) as open_pr:
            self.client.post("/api/approve-pr", json={"code": "x"}, headers=A)
            self.client.post("/api/approve-pr", json={"code": "x"}, headers=B)
        calls = [c.kwargs for c in open_pr.call_args_list]
        self.assertEqual((calls[0]["incident_id"], calls[0]["drift_type"]), (a, "semantic"))
        self.assertIsNone(calls[1]["incident_id"])                 # globex has none; acme's is not borrowed

    def test_the_default_tenant_still_works_without_any_header(self):
        events = self.run_stream("syntactic", vendor_400())
        self.assertIn("gate", [e["step"] for e in events])
        self.assertEqual(len(self.client.get("/api/incidents").json()), 1)


class LiveEventTests(TenantTestCase):
    def test_a_run_publishes_only_to_its_own_tenants_channel(self):
        qa, qb, qd = (broker_module.broker.subscribe(t) for t in ("acme", "globex", "default"))
        self.run_stream("syntactic", vendor_400(), headers=A)
        steps = []
        while not qa.empty():
            steps.append(qa.get_nowait()["step"])
        self.assertIn("gate", steps)
        self.assertEqual(steps[0], "system")
        self.assertTrue(qb.empty())
        self.assertTrue(qd.empty())

    def test_the_stream_still_returns_every_event_to_the_caller(self):
        qa = broker_module.broker.subscribe("acme")
        events = self.run_stream("syntactic", vendor_400(), headers=A)
        published = []
        while not qa.empty():
            published.append(qa.get_nowait())
        self.assertEqual([e["step"] for e in events], [e["step"] for e in published])

    def test_the_live_feed_delivers_only_the_subscribed_tenants_events(self):
        async def scenario():
            gen_a = server.tenant_event_stream("acme", heartbeat_s=0.2, poll_s=0.02)
            gen_b = server.tenant_event_stream("globex", heartbeat_s=0.2, poll_s=0.02)
            self.assertEqual(await gen_a.__anext__(), ": connected\n\n")
            self.assertEqual(await gen_b.__anext__(), ": connected\n\n")
            broker_module.broker.publish("acme", {"step": "node_llm", "msg": "secret schema diff"})
            frame_a = await gen_a.__anext__()
            frame_b = await asyncio.wait_for(gen_b.__anext__(), timeout=2)    # only a heartbeat, never the diff
            await gen_a.aclose()
            await gen_b.aclose()
            return frame_a, frame_b

        frame_a, frame_b = asyncio.run(scenario())
        self.assertIn("secret schema diff", frame_a)
        self.assertEqual(frame_b, ": keep-alive\n\n")
        self.assertEqual(broker_module.broker.subscriber_count("acme"), 0)    # unsubscribed on close

    def test_the_events_endpoint_requires_a_valid_tenant(self):
        self.assertEqual(self.client.get("/api/events?tenant=bad%20id").status_code, 400)


class MonitorAndAgentTenantTests(TenantTestCase):
    def test_monitors_are_per_tenant_and_stable(self):
        a1, a2 = product_backend.get_monitor("acme"), product_backend.get_monitor("acme")
        b = product_backend.get_monitor("globex")
        self.assertIs(a1, a2)
        self.assertIsNot(a1, b)
        self.assertIsNot(a1, product_backend.get_monitor())
        self.assertIs(product_backend.get_monitor(), product_backend.get_monitor("default"))

    def test_call_vendor_passes_the_tenant_to_the_agent_for_other_tenants_only(self):
        from tests.test_product_backend import FakeAgent, ok  # noqa: F401
        import httpx
        agent = FakeAgent()
        url = "http://v/pay"
        with mock.patch.object(product_backend.httpx, "post",
                               side_effect=[ok(9900.0), ok(9900.0)]):
            product_backend.call_vendor({"a": 1}, target_url=url, agent=agent, tenant="acme")
            product_backend.call_vendor({"a": 1}, target_url=url, agent=agent)
        self.assertEqual(agent.calls[0]["observation"]["tenant"], "acme")
        self.assertNotIn("tenant", agent.calls[1]["observation"])
        self.assertTrue(product_backend.get_monitor("acme").budget_exceeded)
        self.assertTrue(product_backend.get_monitor().budget_exceeded)
        self.assertEqual(httpx.__name__, "httpx")

    def test_the_agent_records_the_incident_under_the_tenant(self):
        class Graph:
            def invoke(self, state):
                return {"verification_status": "success", "healed_payload": {}, "t_llm": 0.0}

        with mock.patch.object(aegis_agent, "build_aegis_graph", return_value=Graph()), \
             mock.patch.object(aegis_agent.httpx, "post"):
            aegis_agent.heal_and_retry({"a": 1}, "err", "http://v", drift_type="semantic",
                                       observation={"tenant": "acme"})
            aegis_agent.heal_and_retry({"a": 1}, "err", "http://v", drift_type="semantic")
        self.assertEqual(len(aegis_db.get_all_incidents(tenant="acme")), 1)
        self.assertEqual(len(aegis_db.get_all_incidents(tenant="default")), 1)


if __name__ == "__main__":
    unittest.main()
