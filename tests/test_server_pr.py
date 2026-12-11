import os
import tempfile
import unittest
from unittest import mock

from tests.agent_stubs import import_agent

import_agent()  # puts a stubbed aegis_agent in sys.modules before server imports it

from fastapi.testclient import TestClient  # noqa: E402

import aegis_db  # noqa: E402
import gitops  # noqa: E402
import product_backend  # noqa: E402
import server  # noqa: E402
from tier1_monitor import Tier1Monitor  # noqa: E402


class ServerPrTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {"AUTOHEAL_DB_PATH": os.path.join(self._tmp.name, "a.db")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)
        self.client = TestClient(server.app)

    def test_approve_pr_uses_gitops_with_the_latest_incident(self):
        iid = aegis_db.create_incident("u", {}, "e", drift_type="semantic")
        aegis_db.log_route(iid, "confirm", "semantic drift is never auto-applied")
        result = gitops.PRResult(gitops.OPENED, 5, "https://gh/pr/5", "b")
        with mock.patch.object(gitops.GitOps, "open_fix_pr", return_value=result) as open_pr:
            resp = self.client.post("/api/approve-pr", json={"code": "x = 1", "source_file": "a.py"})
        self.assertEqual(resp.json(), {"status": "success", "pr_url": "https://gh/pr/5", "pr_status": "opened"})
        _, kwargs = open_pr.call_args
        self.assertEqual(kwargs["incident_id"], iid)
        self.assertEqual(kwargs["drift_type"], "semantic")
        self.assertEqual(kwargs["route"], "confirm")
        self.assertTrue(kwargs["approved"])

    def test_approve_pr_error_is_500(self):
        with mock.patch.object(gitops.GitOps, "open_fix_pr", side_effect=gitops.GitOpsError("no token")):
            resp = self.client.post("/api/approve-pr", json={"code": "x"})
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json()["message"], "no token")

    def test_rollback_success(self):
        result = gitops.PRResult(gitops.ROLLBACK_OPENED, 9, "https://gh/pr/9", "b")
        with mock.patch.object(gitops.GitOps, "rollback", return_value=result) as rb:
            resp = self.client.post("/api/rollback/7")
        rb.assert_called_once_with(7, tenant="default")
        self.assertEqual(resp.json()["pr_status"], "rollback_opened")

    def test_rollback_after_window_is_refused_with_409(self):
        with mock.patch.object(gitops.GitOps, "rollback", side_effect=gitops.RollbackRefused("window closed")):
            resp = self.client.post("/api/rollback/7")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["status"], "refused")


class DashboardStateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {"AUTOHEAL_DB_PATH": os.path.join(self._tmp.name, "a.db")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)
        monitor = mock.patch.object(product_backend, "_monitor", Tier1Monitor(k=5, h=50, mu0=100))
        monitor.start()
        self.addCleanup(monitor.stop)
        self.client = TestClient(server.app)

    def healed(self, route, drift="syntactic", reason="r"):
        iid = aegis_db.create_incident("u", {}, "e", drift_type=drift)
        aegis_db.log_route(iid, route, reason, drift)
        aegis_db.update_incident_status(iid, "healed")
        return iid

    def test_empty_state(self):
        state = self.client.get("/api/state").json()
        self.assertEqual((state["pending"], state["rollback"]), ([], []))
        self.assertEqual(state["budget"]["statistic"], 0.0)
        self.assertFalse(state["budget"]["exceeded"])
        self.assertEqual(state["budget"]["budget"], 50.0)

    def test_pending_queue_holds_confirm_routed_incidents_only(self):
        held = self.healed("confirm", "semantic", "semantic drift is never auto-applied")
        self.healed("auto_merge")
        unverified = aegis_db.create_incident("u", {}, "e")   # never healed, no route
        state = self.client.get("/api/state").json()
        self.assertEqual([p["id"] for p in state["pending"]], [held])
        self.assertEqual(state["pending"][0]["route_reason"], "semantic drift is never auto-applied")
        self.assertNotIn(unverified, [p["id"] for p in state["pending"]])

    def test_an_approved_incident_leaves_the_queue(self):
        iid = self.healed("confirm")
        aegis_db.log_pr(iid, "b", "f", status="pending_human_approval", pr_number=5)
        self.assertEqual(len(self.client.get("/api/state").json()["pending"]), 1)   # PR open, not yet approved
        aegis_db.log_pr(iid, "b", "f", status="opened", pr_number=6)
        self.assertEqual(self.client.get("/api/state").json()["pending"], [])

    def test_rollback_candidates_carry_the_seconds_left(self):
        import time
        iid = self.healed("auto_merge")
        aegis_db.log_pr(iid, "b", "f", "http://pr/7", "auto_merged", pr_number=7, rollback_deadline=time.time() + 120)
        aegis_db.log_pr(iid, "b", "f", "http://pr/8", "opened", pr_number=8)   # not auto-merged: excluded
        rows = self.client.get("/api/state").json()["rollback"]
        self.assertEqual([r["pr_number"] for r in rows], [7])
        self.assertTrue(115 < rows[0]["seconds_left"] <= 120)

    def test_expired_window_shows_zero_seconds_left(self):
        import time
        iid = self.healed("auto_merge")
        aegis_db.log_pr(iid, "b", "f", "u", "auto_merged", pr_number=7, rollback_deadline=time.time() - 5)
        self.assertEqual(self.client.get("/api/state").json()["rollback"][0]["seconds_left"], 0.0)

    def test_budget_meter_follows_the_monitor_and_confirm_baseline_clears_it(self):
        monitor = product_backend.get_monitor()
        monitor.observe({"amount_charged": 9900.0})
        state = self.client.get("/api/state").json()["budget"]
        self.assertTrue(state["exceeded"])
        self.assertGreater(state["statistic"], 50)
        cleared = self.client.post("/api/confirm-baseline").json()
        self.assertFalse(cleared["exceeded"])
        self.assertEqual(cleared["statistic"], 0.0)
        self.assertFalse(self.client.get("/api/state").json()["budget"]["exceeded"])

    def test_dashboard_page_has_the_new_panels(self):
        html = open(os.path.join(os.path.dirname(server.__file__), "dashboard.html"), encoding="utf-8").read()
        for marker in ("gate-card", "budget-meter", "pending-queue", "rollback-row", "drift-badge", "countdown",
                       "/api/state", "/api/confirm-baseline", "/api/rollback/"):
            self.assertIn(marker, html)


if __name__ == "__main__":
    unittest.main()
