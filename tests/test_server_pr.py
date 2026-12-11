import os
import tempfile
import unittest
from unittest import mock

from tests.agent_stubs import import_agent

import_agent()  # puts a stubbed aegis_agent in sys.modules before server imports it

from fastapi.testclient import TestClient  # noqa: E402

import aegis_db  # noqa: E402
import gitops  # noqa: E402
import server  # noqa: E402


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
        rb.assert_called_once_with(7)
        self.assertEqual(resp.json()["pr_status"], "rollback_opened")

    def test_rollback_after_window_is_refused_with_409(self):
        with mock.patch.object(gitops.GitOps, "rollback", side_effect=gitops.RollbackRefused("window closed")):
            resp = self.client.post("/api/rollback/7")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["status"], "refused")


if __name__ == "__main__":
    unittest.main()
