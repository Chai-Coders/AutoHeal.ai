import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from fastapi.testclient import TestClient  # noqa: E402

import mock_vendor  # noqa: E402

NESTED = {"transaction": {"total_amount": 99.0, "user_uuid": "u-1"}}
FLAT = {"user_id": 12345, "amount": 99.0}


class VendorTestCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"AUTOHEAL_VENDOR_ADMIN": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        mock_vendor.state.reset()
        self.addCleanup(mock_vendor.state.reset)
        self.client = TestClient(mock_vendor.app)

    def configure(self, **body):
        resp = self.client.post("/admin/config", json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()


class DefaultBehaviourTests(VendorTestCase):
    def test_flat_payload_rejected_with_400(self):
        resp = self.client.post("/pay", json=FLAT)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("transaction", resp.json()["detail"])

    def test_nested_payload_succeeds(self):
        resp = self.client.post("/pay", json=NESTED)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["status"], "success")
        self.assertEqual(body["transaction_id"], "txn_987654321")
        self.assertEqual(body["amount_charged"], 99.0)

    def test_dry_run_shape_unchanged(self):
        resp = self.client.post("/pay", json=NESTED, headers={"X-Dry-Run": "true", "Idempotency-Key": "k1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.json(),
            {
                "status": "dry_run_success",
                "message": "Schema validated. No payment processed.",
                "idempotency_key": "k1",
            },
        )

    def test_dry_run_still_validates_schema(self):
        resp = self.client.post("/pay", json=FLAT, headers={"X-Dry-Run": "true"})
        self.assertEqual(resp.status_code, 400)

    def test_non_object_payload_is_400_not_500(self):
        self.assertEqual(self.client.post("/pay", json=[1, 2]).status_code, 400)


class SemanticDriftTests(VendorTestCase):
    def test_scale_100x_is_silent_200(self):
        self.configure(scale=100)
        resp = self.client.post("/pay", json=NESTED)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["amount_charged"], 9900.0)
        self.assertEqual(resp.json()["status"], "success")

    def test_increment_adds_per_request(self):
        self.configure(increment=6)
        values = []
        for _ in range(20):
            payload = {"transaction": {"total_amount": 100.0, "user_uuid": "u"}}
            values.append(self.client.post("/pay", json=payload).json()["amount_charged"])
        self.assertEqual(values, [100.0 + 6.0 * n for n in range(1, 21)])

    def test_dry_run_never_returns_charged_amount_and_does_not_count(self):
        self.configure(scale=100, increment=6)
        resp = self.client.post("/pay", json=NESTED, headers={"X-Dry-Run": "true"})
        self.assertNotIn("amount_charged", resp.json())
        self.assertEqual(mock_vendor.state.snapshot()["calls"], 0)

    def test_rejected_requests_are_not_counted(self):
        self.client.post("/pay", json=FLAT)
        self.assertEqual(mock_vendor.state.snapshot()["calls"], 0)

    def test_scale_and_increment_combine(self):
        self.configure(scale=2, increment=1)
        self.assertEqual(self.client.post("/pay", json=NESTED).json()["amount_charged"], 99.0 * 2 + 1)


class SchemaSwitchTests(VendorTestCase):
    def test_v1_accepts_flat_and_rejects_nested(self):
        self.configure(schema="v1")
        ok = self.client.post("/pay", json=FLAT)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["amount_charged"], 99.0)
        self.assertEqual(self.client.post("/pay", json=NESTED).status_code, 400)

    def test_switching_to_v2_makes_flat_drift(self):
        self.configure(schema="v1")
        self.assertEqual(self.client.post("/pay", json=FLAT).status_code, 200)
        self.configure(schema="v2")
        self.assertEqual(self.client.post("/pay", json=FLAT).status_code, 400)


class AdminTests(VendorTestCase):
    def test_reset_restores_defaults_and_counter(self):
        self.configure(schema="v1", scale=100, increment=6)
        self.client.post("/pay", json=FLAT)
        snap = self.configure(reset=True)
        self.assertEqual(snap, {"schema": "v2", "scale": 1.0, "increment": 0.0, "calls": 0})

    def test_reset_then_set_in_one_request(self):
        self.configure(scale=100)
        snap = self.configure(reset=True, increment=3)
        self.assertEqual((snap["scale"], snap["increment"]), (1.0, 3.0))

    def test_get_config(self):
        self.configure(scale=5)
        self.assertEqual(self.client.get("/admin/config").json()["scale"], 5.0)

    def test_validation(self):
        for body in ({"schema": "v9"}, {"scale": "100"}, {"increment": True}, [1]):
            resp = self.client.post("/admin/config", json=body)
            self.assertEqual(resp.status_code, 422, body)
        self.assertEqual(mock_vendor.state.snapshot()["scale"], 1.0)

    def test_admin_disabled_by_default(self):
        with mock.patch.dict(os.environ, {"AUTOHEAL_VENDOR_ADMIN": ""}):
            self.assertEqual(self.client.get("/admin/config").status_code, 404)
            self.assertEqual(self.client.post("/admin/config", json={"scale": 100}).status_code, 404)
        self.assertEqual(mock_vendor.state.snapshot()["scale"], 1.0)


if __name__ == "__main__":
    unittest.main()
