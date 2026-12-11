import os
import tempfile
import unittest
from unittest import mock

from tests.agent_stubs import import_agent

aegis_agent = import_agent()
import aegis_db  # noqa: E402


class FakeGraph:
    def __init__(self, status="success", healed=None):
        self.final = {
            "verification_status": status,
            "healed_payload": healed or {"healed": True},
            "current_error": "dry run rejected",
        }

    def invoke(self, state):
        self.state = state
        return self.final


class HealAndRetryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {"AUTOHEAL_DB_PATH": os.path.join(self._tmp.name, "a.db")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def run_agent(self, drift_type, graph):
        with mock.patch.object(aegis_agent, "build_aegis_graph", return_value=graph), \
             mock.patch.object(aegis_agent.httpx, "post") as post:
            post.return_value.json.return_value = {"status": "success"}
            result = aegis_agent.heal_and_retry(
                {"user_id": 1, "amount": 99.0}, "err", "http://v/pay", drift_type=drift_type)
            return result, post

    def test_syntactic_success_is_replayed(self):
        result, post = self.run_agent("syntactic", FakeGraph())
        post.assert_called_once()
        self.assertEqual(result, {"status": "success"})

    def test_semantic_success_is_never_replayed_live(self):
        result, post = self.run_agent("semantic", FakeGraph())
        post.assert_not_called()
        self.assertEqual(result["status"], "pending_human_approval")
        self.assertEqual(result["drift_type"], "semantic")
        self.assertEqual(result["healed_payload"], {"healed": True})

    def test_unknown_drift_type_is_never_replayed_live(self):
        _, post = self.run_agent("whatever", FakeGraph())
        post.assert_not_called()

    def test_drift_type_is_recorded_on_the_incident(self):
        self.run_agent("semantic", FakeGraph())
        self.assertEqual(aegis_db.get_all_incidents()[0]["drift_type"], "semantic")

    def test_failed_verification_marks_incident_failed(self):
        with self.assertRaises(Exception) as ctx:
            self.run_agent("syntactic", FakeGraph(status="failed"))
        self.assertIn("dry run rejected", str(ctx.exception))
        self.assertEqual(aegis_db.get_all_incidents()[0]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
