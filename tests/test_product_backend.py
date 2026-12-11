import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import httpx  # noqa: E402

import product_backend  # noqa: E402
from tier1_monitor import Tier1Monitor  # noqa: E402

URL = "http://vendor.test/pay"
LEGACY = {"user_id": 12345, "amount": 99.0}


def ok(amount, **extra):
    body = {"status": "success", "transaction_id": "t", "amount_charged": amount}
    body.update(extra)
    return httpx.Response(200, json=body, request=httpx.Request("POST", URL))


def bad_request(detail="Schema Validation Failed"):
    return httpx.Response(400, json={"detail": detail}, request=httpx.Request("POST", URL))


class FakeAgent:
    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = result if result is not None else {"status": "healed"}
        self.error = error

    def heal_and_retry(self, payload, error_msg, target_url, drift_type="syntactic", observation=None):
        self.calls.append(
            {"payload": payload, "error": error_msg, "url": target_url,
             "drift_type": drift_type, "observation": observation}
        )
        if self.error:
            raise self.error
        return self.result


class CallVendorTests(unittest.TestCase):
    def setUp(self):
        self.agent = FakeAgent()
        self.monitor = Tier1Monitor(k=5, h=50, mu0=100)

    def call(self, *responses):
        results = []
        with mock.patch.object(product_backend.httpx, "post", side_effect=list(responses)):
            for _ in responses:
                results.append(product_backend.call_vendor(
                    LEGACY, target_url=URL, monitor=self.monitor, agent=self.agent))
        return results

    def test_normal_responses_trigger_no_agent_call(self):
        results = self.call(*[ok(100.0 + (i % 3) * 0.5) for i in range(50)])
        self.assertEqual(self.agent.calls, [])
        self.assertEqual(results[0]["status"], "success")

    def test_100x_response_triggers_exactly_one_semantic_invocation(self):
        results = self.call(ok(100.0), ok(100.0), ok(9900.0), ok(9900.0), ok(9900.0))
        self.assertEqual(len(self.agent.calls), 1)
        call = self.agent.calls[0]
        self.assertEqual(call["drift_type"], "semantic")
        self.assertEqual(call["payload"], LEGACY)
        self.assertIn("9900", call["error"])
        self.assertEqual(call["observation"]["candidate"].step, 3)
        self.assertTrue(call["observation"]["budget_exceeded"])  # a 100x jump also exceeds the budget
        self.assertEqual(call["observation"]["response"]["amount_charged"], 9900.0)
        # the consumer still receives the vendor's own body
        self.assertEqual(results[2]["amount_charged"], 9900.0)

    def test_http_400_still_delegates_as_syntactic(self):
        results = self.call(bad_request("nested transaction required"))
        self.assertEqual(len(self.agent.calls), 1)
        self.assertEqual(self.agent.calls[0]["drift_type"], "syntactic")
        self.assertEqual(self.agent.calls[0]["error"], "nested transaction required")
        self.assertEqual(self.agent.calls[0]["observation"], {"budget_exceeded": False})
        self.assertEqual(results[0], {"status": "healed"})

    def test_http_400_agent_failure_returns_failed(self):
        self.agent = FakeAgent(error=RuntimeError("boom"))
        results = self.call(bad_request())
        self.assertEqual(results[0], {"status": "failed", "reason": "boom"})

    def test_other_http_errors_are_raised(self):
        resp = httpx.Response(500, json={}, request=httpx.Request("POST", URL))
        with mock.patch.object(product_backend.httpx, "post", return_value=resp):
            with self.assertRaises(httpx.HTTPStatusError):
                product_backend.call_vendor(LEGACY, target_url=URL, monitor=self.monitor, agent=self.agent)
        self.assertEqual(self.agent.calls, [])

    def test_agent_failure_on_a_200_does_not_break_the_success_path(self):
        self.agent = FakeAgent(error=RuntimeError("boom"))
        results = self.call(ok(9900.0))
        self.assertEqual(results[0]["amount_charged"], 9900.0)
        self.assertEqual(len(self.agent.calls), 1)

    def test_structure_change_on_a_200_triggers_syntactic(self):
        self.call(ok(100.0))
        self.call(httpx.Response(200, json={"status": "success", "total": 100.0},
                                 request=httpx.Request("POST", URL)))
        self.assertEqual([c["drift_type"] for c in self.agent.calls], ["syntactic"])
        self.assertIn("Added fields", self.agent.calls[0]["error"])

    def test_non_json_and_non_object_bodies_are_passed_through(self):
        text = httpx.Response(200, text="ok", request=httpx.Request("POST", URL))
        arr = httpx.Response(200, json=[1, 2], request=httpx.Request("POST", URL))
        results = self.call(text, arr)
        self.assertEqual(results, ["ok", [1, 2]])
        self.assertEqual(self.agent.calls, [])


class MonitorSingletonTests(unittest.TestCase):
    def test_get_monitor_is_built_once_from_env(self):
        product_backend._monitor = None
        with mock.patch.dict(os.environ, {"TIER1_K": "7"}):
            first = product_backend.get_monitor()
        self.assertEqual(first.k, 7.0)
        self.assertIs(product_backend.get_monitor(), first)
        product_backend._monitor = None


if __name__ == "__main__":
    unittest.main()
