import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import aegis_db  # noqa: E402

OLD_SCHEMA = """
CREATE TABLE incidents (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at      TEXT    NOT NULL DEFAULT (datetime('now')),
    target_url      TEXT    NOT NULL,
    original_payload TEXT   NOT NULL,
    error_message   TEXT    NOT NULL,
    source_file     TEXT,
    status          TEXT    NOT NULL DEFAULT 'open'
);
"""


class DbTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_file = os.path.join(self._tmp.name, "audit.db")
        self._old_env = os.environ.get("AUTOHEAL_DB_PATH")
        os.environ["AUTOHEAL_DB_PATH"] = self.db_file

    def tearDown(self):
        if self._old_env is None:
            os.environ.pop("AUTOHEAL_DB_PATH", None)
        else:
            os.environ["AUTOHEAL_DB_PATH"] = self._old_env
        self._tmp.cleanup()


class AuditDbTests(DbTestCase):
    def _columns(self):
        conn = sqlite3.connect(self.db_file)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(incidents)")}
        conn.close()
        return cols

    def test_fresh_db_has_new_columns(self):
        aegis_db.get_connection().close()
        self.assertTrue(set(aegis_db.INCIDENT_MIGRATION_COLUMNS) <= self._columns())

    def test_old_db_is_migrated_and_keeps_rows(self):
        conn = sqlite3.connect(self.db_file)
        conn.executescript(OLD_SCHEMA)
        conn.execute(
            "INSERT INTO incidents (target_url, original_payload, error_message) VALUES ('u', '{}', 'e')"
        )
        conn.commit()
        conn.close()

        incidents = aegis_db.get_all_incidents()
        self.assertEqual(len(incidents), 1)
        self.assertIsNone(incidents[0]["drift_type"])
        self.assertTrue(set(aegis_db.INCIDENT_MIGRATION_COLUMNS) <= self._columns())

    def test_migration_is_idempotent(self):
        aegis_db.get_connection().close()
        aegis_db.get_connection().close()
        aegis_db.get_connection().close()

    def test_new_incident_defaults_to_syntactic(self):
        iid = aegis_db.create_incident("u", {"a": 1}, "err")
        row = aegis_db.get_incident_detail(iid)["incident"]
        self.assertEqual(row["drift_type"], "syntactic")

    def test_new_incident_with_explicit_drift_type(self):
        iid = aegis_db.create_incident("u", {"a": 1}, "err", drift_type="semantic")
        self.assertEqual(aegis_db.get_incident_detail(iid)["incident"]["drift_type"], "semantic")

    def test_log_route(self):
        iid = aegis_db.create_incident("u", {}, "err")
        aegis_db.log_route(iid, "confirm", "semantic drift is never auto-applied", drift_type="semantic")
        row = aegis_db.get_incident_detail(iid)["incident"]
        self.assertEqual(row["route"], "confirm")
        self.assertEqual(row["route_reason"], "semantic drift is never auto-applied")
        self.assertEqual(row["drift_type"], "semantic")

    def test_log_route_keeps_drift_type_when_not_given(self):
        iid = aegis_db.create_incident("u", {}, "err", drift_type="semantic")
        aegis_db.log_route(iid, "confirm", "r")
        self.assertEqual(aegis_db.get_incident_detail(iid)["incident"]["drift_type"], "semantic")

    def test_log_latency(self):
        iid = aegis_db.create_incident("u", {}, "err")
        aegis_db.log_latency(iid, 9.812, 8.5)
        row = aegis_db.get_incident_detail(iid)["incident"]
        self.assertAlmostEqual(row["t_total_s"], 9.812)
        self.assertAlmostEqual(row["t_llm_s"], 8.5)

    def test_log_policy(self):
        iid = aegis_db.create_incident("u", {}, "err")
        aegis_db.log_policy({"k": 5, "budget": 50}, incident_id=iid)
        conn = aegis_db.get_connection()
        rows = conn.execute("SELECT incident_id, policy FROM policy_log").fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["incident_id"], iid)
        self.assertEqual(rows[0]["policy"], '{"budget": 50, "k": 5}')


class OrderingTests(DbTestCase):
    def test_latest_incident_is_the_newest_even_within_the_same_second(self):
        ids = [aegis_db.create_incident("u", {"n": i}, "e") for i in range(5)]
        newest_first = [r["id"] for r in aegis_db.get_all_incidents()]
        self.assertEqual(newest_first, sorted(ids, reverse=True))
        self.assertEqual(aegis_db.get_all_incidents(limit=1)[0]["id"], ids[-1])

    def test_steps_and_prs_keep_insertion_order(self):
        iid = aegis_db.create_incident("u", {}, "e")
        for name in ("fetch_docs", "diagnose", "sandbox", "verify"):
            aegis_db.log_agent_step(iid, name)
        aegis_db.log_pr(iid, "b1", "f", status="a")
        aegis_db.log_pr(iid, "b2", "f", status="b")
        detail = aegis_db.get_incident_detail(iid)
        self.assertEqual([s["step_name"] for s in detail["steps"]], ["fetch_docs", "diagnose", "sandbox", "verify"])
        self.assertEqual([p["status"] for p in detail["prs"]], ["a", "b"])


class LatencyReportTests(DbTestCase):
    def test_report_table_and_mean(self):
        import latency_report
        for total, llm in ((10.0, 8.0), (20.0, 12.0)):
            iid = aegis_db.create_incident("u", {}, "e")
            aegis_db.log_latency(iid, total, llm)
        aegis_db.create_incident("u", {}, "e")  # no latency: excluded
        data = latency_report.rows()
        self.assertEqual(len(data), 2)
        table = latency_report.format_table(data)
        self.assertIn("mean", table)
        self.assertIn("15.000s", table)      # mean total
        self.assertIn("5.000s", table)       # mean middleware = 15 - 10
        self.assertEqual(len(latency_report.rows(limit=1)), 1)

    def test_empty_report(self):
        import latency_report
        self.assertIn("no incidents", latency_report.format_table(latency_report.rows()))


if __name__ == "__main__":
    unittest.main()
