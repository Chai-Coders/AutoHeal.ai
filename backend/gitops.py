"""
GitOps: open fix pull requests, optionally auto-merge, and roll back.

Statuses recorded in pr_history:
    opened                  PR opened after a human approved it
    auto_merged             PR merged by the risk gate's auto_merge route
    pending_human_approval  PR opened but held for a human (confirm route)
    rollback_opened         a revert PR was opened (also set on the original PR)
    failed                  the GitHub operation failed

Safety:
    - Auto-merge is opt-in: AUTOHEAL_AUTO_MERGE=1 (default off).
    - Even then it needs route == auto_merge AND drift_type == syntactic, so a
      semantic fix can never be merged here whatever the caller passes.
    - A merged PR can be rolled back only inside AUTOHEAL_ROLLBACK_WINDOW_S seconds.
"""
import os
import time
from dataclasses import dataclass
from typing import Optional

import aegis_db

OPENED = "opened"
AUTO_MERGED = "auto_merged"
PENDING_HUMAN_APPROVAL = "pending_human_approval"
ROLLBACK_OPENED = "rollback_opened"
FAILED = "failed"

DEFAULT_ROLLBACK_WINDOW_S = 3600.0
PATCH_MARKER = "# --- AUTOHEAL.AI AUTO-PATCH ---"


class GitOpsError(Exception):
    """ A GitHub operation failed. """


class RollbackRefused(GitOpsError):
    """ Rollback is not allowed (unknown PR, not auto-merged, or window closed). """


def auto_merge_enabled() -> bool:
    return os.environ.get("AUTOHEAL_AUTO_MERGE", "") == "1"


def rollback_window_s() -> float:
    return float(os.environ.get("AUTOHEAL_ROLLBACK_WINDOW_S", DEFAULT_ROLLBACK_WINDOW_S))


@dataclass
class PRResult:
    status: str
    pr_number: Optional[int] = None
    pr_url: Optional[str] = None
    branch: Optional[str] = None
    merged: bool = False
    rollback_deadline: Optional[float] = None


def _default_client(token: str):
    from github import Github  # imported lazily so the module loads without PyGithub
    return Github(token)


class GitOps:
    def __init__(self, token=None, repo_name=None, base="main", client_factory=_default_client, clock=time.time):
        self.token = token if token is not None else os.getenv("GITHUB_TOKEN")
        self.repo_name = repo_name or os.getenv("GITHUB_REPO_NAME", "yourusername/autoheal-test-repo")
        self.base = base
        self._client_factory = client_factory
        self._clock = clock

    def _repo(self):
        if not self.token:
            raise GitOpsError("GitHub token not configured in .env")
        return self._client_factory(self.token).get_repo(self.repo_name)

    @staticmethod
    def _branch_name(prefix: str) -> str:
        return f"{prefix}-{os.urandom(4).hex()}"

    def open_fix_pr(
        self,
        source_file: str,
        code: str,
        incident_id: Optional[int] = None,
        route: str = "confirm",
        reason: str = "",
        drift_type: str = "syntactic",
        approved: bool = False,
    ) -> PRResult:
        """
        Commit the patch to a new branch and open a PR.

        Merges it only when AUTOHEAL_AUTO_MERGE=1, route is auto_merge and the
        drift is syntactic. Otherwise the PR is left open: status "opened" if a
        human approved it, else "pending_human_approval".
        """
        branch = None
        try:
            repo = self._repo()
            main_branch = repo.get_branch(self.base)
            branch = self._branch_name("autoheal-fix")
            repo.create_git_ref(ref=f"refs/heads/{branch}", sha=main_branch.commit.sha)
            self._commit_patch(repo, source_file, code, branch, main_branch.commit.sha)

            pr = repo.create_pull(
                title=f"[AutoHeal.ai] Automated {drift_type} drift patch",
                body=self._pr_body(source_file, drift_type, route, reason),
                head=branch,
                base=self.base,
            )

            merge_sha = deadline = None
            if route == "auto_merge" and drift_type == "syntactic" and auto_merge_enabled():
                merge = pr.merge(merge_method="squash")
                if merge.merged:
                    status, merge_sha = AUTO_MERGED, merge.sha
                    deadline = self._clock() + rollback_window_s()
                else:
                    status = PENDING_HUMAN_APPROVAL
            else:
                status = OPENED if approved else PENDING_HUMAN_APPROVAL

            if incident_id:
                aegis_db.log_pr(
                    incident_id, branch, source_file, pr.html_url, status,
                    pr_number=pr.number, merge_sha=merge_sha, rollback_deadline=deadline,
                )
            return PRResult(status, pr.number, pr.html_url, branch, status == AUTO_MERGED, deadline)
        except Exception as e:
            if incident_id:
                aegis_db.log_pr(incident_id, branch or "unknown", source_file, status=FAILED)
            if isinstance(e, GitOpsError):
                raise
            raise GitOpsError(str(e)) from e

    @staticmethod
    def _pr_body(source_file, drift_type, route, reason) -> str:
        lines = [
            f"AutoHeal.ai detected {drift_type} drift, generated a transformation patch and "
            "verified it via dry-run shadow execution.",
            "",
            f"**Target file:** `{source_file}`",
            f"**Gate route:** `{route}`" + (f" ({reason})" if reason else ""),
            "",
            "**Review the mapping logic carefully before merging.**",
        ]
        return "\n".join(lines)

    @staticmethod
    def _commit_patch(repo, path, code, branch, base_sha):
        message = "fix(autoheal): auto-remediate schema drift"
        try:
            current = repo.get_contents(path, ref=base_sha)
        except Exception:
            repo.create_file(path=path, message=message, content=f"{PATCH_MARKER}\n{code}\n", branch=branch)
            return
        updated = f"{current.decoded_content.decode('utf-8')}\n\n{PATCH_MARKER}\n{code}\n"
        repo.update_file(path=current.path, message=message, content=updated, sha=current.sha, branch=branch)

    def rollback(self, pr_number: int, tenant: Optional[str] = None) -> PRResult:
        """
        Open a revert PR for an auto-merged PR. Refused once the rollback window has
        passed, for unknown PRs, and for PRs that were not auto-merged.
        """
        record = aegis_db.get_pr_by_number(pr_number, tenant)   # another tenant's PR looks unknown
        if record is None:
            raise RollbackRefused(f"PR #{pr_number} is not known")
        if record["status"] != AUTO_MERGED:
            raise RollbackRefused(f"PR #{pr_number} is not an auto-merged PR (status: {record['status']})")
        deadline = record.get("rollback_deadline")
        if deadline is None or self._clock() > deadline:
            raise RollbackRefused(f"Rollback window for PR #{pr_number} has closed")

        try:
            repo = self._repo()
            merged_pr = repo.get_pull(pr_number)
            merge_commit = repo.get_commit(record["merge_sha"])
            parent_sha = merge_commit.parents[0].sha
            main_branch = repo.get_branch(self.base)

            branch = self._branch_name("autoheal-rollback")
            repo.create_git_ref(ref=f"refs/heads/{branch}", sha=main_branch.commit.sha)
            message = f"revert(autoheal): roll back PR #{pr_number}"
            for changed in merged_pr.get_files():
                self._restore_file(repo, changed, parent_sha, branch, message)

            pr = repo.create_pull(
                title=f"[AutoHeal.ai] Roll back PR #{pr_number}",
                body=f"Reverts the auto-merged AutoHeal.ai patch from #{pr_number}.",
                head=branch,
                base=self.base,
            )
        except Exception as e:
            if isinstance(e, GitOpsError):
                raise
            raise GitOpsError(str(e)) from e

        aegis_db.update_pr_status(pr_number, ROLLBACK_OPENED)
        aegis_db.log_pr(
            record["incident_id"], branch, record["target_file"], pr.html_url, ROLLBACK_OPENED,
            pr_number=pr.number,
        )
        return PRResult(ROLLBACK_OPENED, pr.number, pr.html_url, branch)

    @staticmethod
    def _restore_file(repo, changed, parent_sha, branch, message):
        """ Put a file back to its state before the merge (delete it if the PR added it). """
        current = repo.get_contents(changed.filename, ref=branch)
        if changed.status == "added":
            repo.delete_file(path=changed.filename, message=message, sha=current.sha, branch=branch)
            return
        before = repo.get_contents(changed.filename, ref=parent_sha)
        repo.update_file(
            path=changed.filename, message=message, content=before.decoded_content.decode("utf-8"),
            sha=current.sha, branch=branch,
        )
