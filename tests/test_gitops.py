import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

import aegis_db  # noqa: E402
import gitops  # noqa: E402


class FakeContents:
    def __init__(self, text, sha="blob1", path="integrations/stripe_integration.py"):
        self.decoded_content = text.encode()
        self.sha = sha
        self.path = path


class FakePR:
    def __init__(self, repo, number, merged=True):
        self.repo, self.number = repo, number
        self.html_url = f"https://github.test/pr/{number}"
        self._merged = merged
        self.merge_calls = []

    def merge(self, merge_method="merge"):
        self.merge_calls.append(merge_method)
        return SimpleNamespace(merged=self._merged, sha="mergesha")

    def get_files(self):
        return self.repo.changed_files


class FakeRepo:
    def __init__(self, merge_ok=True, fail_create_pull=False):
        self.contents = {}
        self.changed_files = [SimpleNamespace(filename="integrations/stripe_integration.py", status="modified")]
        self.calls = []
        self.prs = {}
        self.merge_ok, self.fail_create_pull = merge_ok, fail_create_pull
        self._next_pr = 22

    def get_branch(self, name):
        return SimpleNamespace(commit=SimpleNamespace(sha="mainsha"))

    def create_git_ref(self, ref, sha):
        self.calls.append(("create_git_ref", ref, sha))

    def get_contents(self, path, ref=None):
        for key in ((path, ref), (path, None)):
            if key in self.contents:
                return self.contents[key]
        raise Exception("404 not found")

    def create_file(self, **kw):
        self.calls.append(("create_file", kw))

    def update_file(self, **kw):
        self.calls.append(("update_file", kw))

    def delete_file(self, **kw):
        self.calls.append(("delete_file", kw))

    def create_pull(self, **kw):
        if self.fail_create_pull:
            raise Exception("422 validation failed")
        self._next_pr += 1
        pr = FakePR(self, self._next_pr, merged=self.merge_ok)
        pr.kwargs = kw
        self.prs[pr.number] = pr
        return pr

    def get_pull(self, number):
        return self.prs[number]

    def get_commit(self, sha):
        return SimpleNamespace(parents=[SimpleNamespace(sha="parentsha")])


class GitOpsTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        env = {"AUTOHEAL_DB_PATH": os.path.join(self._tmp.name, "a.db")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)
        self.repo = FakeRepo()
        self.now = 1000.0
        self.incident = aegis_db.create_incident("u", {}, "e")

    def ops(self, repo=None, token="tok"):
        repo = repo or self.repo
        client = SimpleNamespace(get_repo=lambda name: repo)
        return gitops.GitOps(token=token, repo_name="o/r", client_factory=lambda t: client, clock=lambda: self.now)

    def env(self, **kw):
        p = mock.patch.dict(os.environ, kw)
        p.start()
        self.addCleanup(p.stop)

    def pr_row(self, number):
        return aegis_db.get_pr_by_number(number)


class OpenPrTests(GitOpsTestCase):
    def test_confirm_route_opens_pr_without_merging(self):
        self.repo.contents[("integrations/stripe_integration.py", "mainsha")] = FakeContents("old = 1")
        res = self.ops().open_fix_pr("integrations/stripe_integration.py", "def f(): pass",
                                     incident_id=self.incident, route="confirm", reason="r")
        self.assertEqual(res.status, gitops.PENDING_HUMAN_APPROVAL)
        self.assertFalse(res.merged)
        self.assertEqual(self.repo.prs[res.pr_number].merge_calls, [])
        kind, kw = self.repo.calls[-1]
        self.assertEqual(kind, "update_file")
        self.assertIn("old = 1", kw["content"])
        self.assertIn("def f(): pass", kw["content"])
        self.assertEqual(self.pr_row(res.pr_number)["status"], gitops.PENDING_HUMAN_APPROVAL)

    def test_new_file_is_created_when_missing(self):
        self.ops().open_fix_pr("new.py", "x = 1", incident_id=self.incident)
        self.assertEqual(self.repo.calls[-1][0], "create_file")

    def test_human_approved_pr_is_opened(self):
        res = self.ops().open_fix_pr("a.py", "x", incident_id=self.incident, approved=True)
        self.assertEqual(res.status, gitops.OPENED)

    def test_pr_body_names_route_and_reason(self):
        res = self.ops().open_fix_pr("a.py", "x", route="confirm", reason="semantic drift is never auto-applied",
                                     drift_type="semantic")
        body = self.repo.prs[res.pr_number].kwargs["body"]
        self.assertIn("confirm", body)
        self.assertIn("semantic drift is never auto-applied", body)


class AutoMergeTests(GitOpsTestCase):
    def merge(self, **kw):
        args = dict(incident_id=self.incident, route="auto_merge", drift_type="syntactic")
        args.update(kw)
        return self.ops().open_fix_pr("a.py", "x", **args)

    def test_off_by_default(self):
        res = self.merge()
        self.assertEqual(res.status, gitops.PENDING_HUMAN_APPROVAL)
        self.assertEqual(self.repo.prs[res.pr_number].merge_calls, [])

    def test_only_the_literal_value_1_enables_it(self):
        for value in ("0", "true", "yes", ""):
            with mock.patch.dict(os.environ, {"AUTOHEAL_AUTO_MERGE": value}):
                self.assertFalse(gitops.auto_merge_enabled(), value)

    def test_enabled_merges_and_records_rollback_deadline(self):
        self.env(AUTOHEAL_AUTO_MERGE="1", AUTOHEAL_ROLLBACK_WINDOW_S="600")
        res = self.merge()
        self.assertEqual(res.status, gitops.AUTO_MERGED)
        self.assertTrue(res.merged)
        self.assertEqual(res.rollback_deadline, 1600.0)
        self.assertEqual(self.repo.prs[res.pr_number].merge_calls, ["squash"])
        row = self.pr_row(res.pr_number)
        self.assertEqual((row["status"], row["merge_sha"], row["rollback_deadline"]),
                         (gitops.AUTO_MERGED, "mergesha", 1600.0))

    def test_semantic_is_never_merged_even_if_route_says_auto_merge(self):
        self.env(AUTOHEAL_AUTO_MERGE="1")
        res = self.merge(drift_type="semantic")
        self.assertFalse(res.merged)
        self.assertEqual(self.repo.prs[res.pr_number].merge_calls, [])

    def test_confirm_route_is_never_merged_when_enabled(self):
        self.env(AUTOHEAL_AUTO_MERGE="1")
        res = self.merge(route="confirm")
        self.assertFalse(res.merged)

    def test_merge_refused_by_github_leaves_pr_pending(self):
        self.env(AUTOHEAL_AUTO_MERGE="1")
        self.repo.merge_ok = False
        res = self.merge()
        self.assertEqual(res.status, gitops.PENDING_HUMAN_APPROVAL)
        self.assertIsNone(res.rollback_deadline)


class FailureTests(GitOpsTestCase):
    def test_github_error_is_logged_and_raised(self):
        with self.assertRaises(gitops.GitOpsError):
            self.ops(FakeRepo(fail_create_pull=True)).open_fix_pr("a.py", "x", incident_id=self.incident)
        conn = aegis_db.get_connection()
        statuses = [r["status"] for r in conn.execute("SELECT status FROM pr_history")]
        conn.close()
        self.assertEqual(statuses, [gitops.FAILED])

    def test_missing_token(self):
        with self.assertRaises(gitops.GitOpsError):
            self.ops(token="").open_fix_pr("a.py", "x")


class RollbackTests(GitOpsTestCase):
    def merged(self):
        self.env(AUTOHEAL_AUTO_MERGE="1", AUTOHEAL_ROLLBACK_WINDOW_S="600")
        self.repo.contents[("integrations/stripe_integration.py", "parentsha")] = FakeContents("before")
        self.repo.contents[("integrations/stripe_integration.py", "autoheal")] = FakeContents("after")
        self.repo.contents[("integrations/stripe_integration.py", None)] = FakeContents("after", sha="cur")
        return self.ops().open_fix_pr("integrations/stripe_integration.py", "x", incident_id=self.incident,
                                      route="auto_merge", drift_type="syntactic")

    def test_rollback_inside_window_opens_revert_pr(self):
        res = self.merged()
        self.now += 599
        rb = self.ops().rollback(res.pr_number)
        self.assertEqual(rb.status, gitops.ROLLBACK_OPENED)
        kind, kw = self.repo.calls[-1]
        self.assertEqual(kind, "update_file")
        self.assertEqual(kw["content"], "before")
        self.assertEqual(self.pr_row(res.pr_number)["status"], gitops.ROLLBACK_OPENED)
        self.assertEqual(self.pr_row(rb.pr_number)["status"], gitops.ROLLBACK_OPENED)
        self.assertEqual(self.repo.prs[rb.pr_number].merge_calls, [])  # a human merges the revert

    def test_rollback_deletes_files_the_patch_added(self):
        res = self.merged()
        self.repo.changed_files = [SimpleNamespace(filename="integrations/stripe_integration.py", status="added")]
        self.ops().rollback(res.pr_number)
        self.assertEqual(self.repo.calls[-1][0], "delete_file")

    def test_rollback_refused_after_window(self):
        res = self.merged()
        self.now += 601
        calls_before = len(self.repo.calls)
        with self.assertRaises(gitops.RollbackRefused):
            self.ops().rollback(res.pr_number)
        self.assertEqual(len(self.repo.calls), calls_before)

    def test_rollback_refused_for_unknown_pr(self):
        with self.assertRaises(gitops.RollbackRefused):
            self.ops().rollback(999)

    def test_rollback_refused_for_pr_that_was_not_auto_merged(self):
        res = self.ops().open_fix_pr("a.py", "x", incident_id=self.incident, approved=True)
        with self.assertRaises(gitops.RollbackRefused):
            self.ops().rollback(res.pr_number)

    def test_second_rollback_is_refused(self):
        res = self.merged()
        self.ops().rollback(res.pr_number)
        with self.assertRaises(gitops.RollbackRefused):
            self.ops().rollback(res.pr_number)

    def test_default_window_is_one_hour(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AUTOHEAL_ROLLBACK_WINDOW_S", None)
            self.assertEqual(gitops.rollback_window_s(), 3600.0)


class DbMigrationTests(GitOpsTestCase):
    def test_old_pr_history_table_is_migrated(self):
        import sqlite3
        path = os.environ["AUTOHEAL_DB_PATH"]
        os.remove(path)
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE pr_history (id INTEGER PRIMARY KEY AUTOINCREMENT, incident_id INTEGER NOT NULL, "
                     "created_at TEXT NOT NULL DEFAULT (datetime('now')), branch_name TEXT, target_file TEXT, "
                     "pr_url TEXT, status TEXT NOT NULL DEFAULT 'pending')")
        conn.commit()
        conn.close()
        aegis_db.get_connection().close()
        conn = sqlite3.connect(path)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(pr_history)")}
        conn.close()
        self.assertTrue({"pr_number", "merge_sha", "rollback_deadline"} <= cols)


if __name__ == "__main__":
    unittest.main()
