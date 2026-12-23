import hashlib
import logging
import re
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import urlsplit

from pydantic import ValidationError

from app.agents.approval_agent import ApprovalAgent, ApprovalError
from app.config import Settings
from app.integrations.backlog import (
    BacklogAPIError,
    BacklogConfigurationError,
    BacklogIntegrationService,
)
from app.integrations.github import (
    GitHubAPIError,
    GitHubClient,
    GitHubPermissionError,
)
from app.schemas.backlog import BacklogIssueBundle
from app.schemas.fix_plan import FixPlan
from app.schemas.github import (
    CreatePullRequestRequest,
    PullRequestCIStatus,
    PullRequestReport,
)
from app.schemas.phase3 import (
    ApprovalRecord,
    CodeChangeReport,
    TestReport,
)
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.git_service import GitError, GitService
from app.services.worktree_service import WorktreeError, WorktreeService


logger = logging.getLogger(__name__)
_SHA = re.compile(r"^[a-f0-9]{40,64}$")


class PullRequestWorkflowError(RuntimeError):
    """A pull request cannot be safely created from the current workflow."""


class PullRequestService:
    def __init__(
        self,
        config: Settings,
        *,
        github_client_factory: Callable[[Settings], GitHubClient] | None = None,
        approvals: ApprovalAgent | None = None,
        worktrees: WorktreeService | None = None,
        git: GitService | None = None,
        artifacts: FixArtifactStore | None = None,
        backlog: BacklogIntegrationService | None = None,
    ):
        self.config = config
        self.github_client_factory = (
            github_client_factory or GitHubClient.from_settings
        )
        self.worktrees = worktrees or WorktreeService(config.worktree_root)
        self.git = git or self.worktrees.git
        self.approvals = approvals or ApprovalAgent(config, self.worktrees)
        self.artifacts = artifacts or FixArtifactStore(config.workspace_dir)
        self.backlog = backlog

    def _verify_github_remote(self, worktree: Path, repository: str) -> None:
        try:
            remote = self.git.get_remote_url(worktree, "origin")
        except GitError as exc:
            raise PullRequestWorkflowError(
                "The approved repository must have an origin GitHub remote"
            ) from exc
        parsed = urlsplit(remote)
        if parsed.scheme:
            remote_host = parsed.hostname
            remote_path = parsed.path
        else:
            match = re.fullmatch(
                r"(?:[^@/:]+@)?([^:/]+):(.+)", remote
            )
            remote_host = match.group(1) if match else None
            remote_path = match.group(2) if match else ""
        path_parts = [
            part for part in remote_path.strip("/").removesuffix(".git").split("/")
            if part
        ]
        api_host = urlsplit(self.config.github_api_url).hostname
        expected_host = (
            "github.com" if api_host == "api.github.com" else api_host
        )
        if (
            not remote_host
            or (parsed.scheme and parsed.scheme not in {"https", "ssh"})
            or remote_host.casefold() != (expected_host or "").casefold()
            or len(path_parts) != 2
            or "/".join(path_parts).casefold() != repository.casefold()
        ):
            raise PullRequestWorkflowError(
                "GitHub repository does not match the approved worktree origin"
            )

    def _load_artifacts(
        self, request: CreatePullRequestRequest
    ) -> tuple[FixPlan, CodeChangeReport, TestReport, ApprovalRecord]:
        try:
            plan_path = self.artifacts.plan_path(
                request.bug_id, request.plan_id
            )
            plan = FixPlan.model_validate(
                self.artifacts.read_json(plan_path)
            )
            latest_plan = FixPlan.model_validate(
                self.artifacts.read_json(
                    self.artifacts.latest_plan_path(request.bug_id)
                )
            )
            change = CodeChangeReport.model_validate(
                self.artifacts.read_json(
                    self.artifacts.latest_report_path(
                        "code-changes", request.bug_id
                    )
                )
            )
            test_report = TestReport.model_validate(
                self.artifacts.read_json(
                    self.artifacts.latest_report_path(
                        "tests", request.bug_id
                    )
                )
            )
        except (ArtifactStoreError, ValidationError) as exc:
            raise PullRequestWorkflowError(
                "Approved fix plan and test artifacts are unavailable"
            ) from exc

        approval = self.approvals.latest_final_approval(request.bug_id)
        if approval is None:
            raise PullRequestWorkflowError(
                "A valid final M5 approval is required"
            )
        if (
            plan.plan_id != request.plan_id
            or latest_plan.plan_id != plan.plan_id
            or latest_plan.plan_version != plan.plan_version
            or change.plan_id != plan.plan_id
            or change.plan_version != plan.plan_version
            or test_report.plan_id != plan.plan_id
            or test_report.plan_version != plan.plan_version
            or test_report.code_change_id != change.code_change_id
            or test_report.test_run_id != approval.test_run_id
            or test_report.diff_sha256 != change.diff_sha256
            or approval.plan_id != plan.plan_id
            or approval.plan_version != plan.plan_version
            or approval.stage != "final"
            or approval.decision != "approved"
            or not approval.valid
            or approval.diff_sha256 != change.diff_sha256
            or change.status != "applied"
            or change.test_only
            or test_report.test_only
            or test_report.overall_status != "passed"
            or plan.business_rule_validation.test_only
        ):
            raise PullRequestWorkflowError(
                "Plan, final approval, code change and passing tests do not match"
            )
        return plan, change, test_report, approval

    def _verify_worktree(
        self,
        request: CreatePullRequestRequest,
        plan: FixPlan,
        change: CodeChangeReport,
        test_report: TestReport,
    ) -> tuple[Path, dict[str, bytes], dict[str, str]]:
        try:
            metadata = self.worktrees.inspect_managed_worktree_by_path(
                request.worktree_path, request.bug_id
            )
        except WorktreeError as exc:
            raise PullRequestWorkflowError(
                "Pull request creation requires the managed fix worktree"
            ) from exc
        worktree = Path(metadata["worktree_path"])
        if (
            worktree.resolve() != Path(plan.worktree_path).resolve()
            or metadata["repository"] != plan.repository
            or metadata["branch_name"] != plan.branch_name
            or metadata["base_commit"] != plan.source_commit
            or metadata["base_commit"] != change.commit_before
            or change.commit_after != plan.source_commit
            or test_report.commit_before != plan.source_commit
            or test_report.commit_after != plan.source_commit
        ):
            raise PullRequestWorkflowError(
                "The worktree or commit does not match the approved plan"
            )
        try:
            if self.git.get_current_commit(worktree) != plan.source_commit:
                raise PullRequestWorkflowError(
                    "The worktree base commit changed after approval"
                )
            diff = self.git.get_diff(worktree)
            status_lines = self.git.get_worktree_status(worktree).splitlines()
            expected_paths = {file.file_path for file in change.changed_files}
            actual_paths = self.git.get_changed_paths(worktree)
        except GitError as exc:
            raise PullRequestWorkflowError(
                "Could not verify the approved worktree"
            ) from exc
        diff_hash = hashlib.sha256(diff.encode("utf-8")).hexdigest()
        if (
            diff != change.diff
            or diff_hash != change.diff_sha256
            or test_report.diff_sha256 != diff_hash
            or actual_paths != expected_paths
            or any(line[:2] != " M" for line in status_lines)
            or {line[3:] for line in status_lines} != expected_paths
        ):
            raise PullRequestWorkflowError(
                "Worktree diff changed after the final approval"
            )

        file_bytes: dict[str, bytes] = {}
        file_modes: dict[str, str] = {}
        for changed_file in change.changed_files:
            relative = PurePosixPath(changed_file.file_path)
            if (
                relative.is_absolute()
                or not relative.parts
                or ".." in relative.parts
                or "\\" in changed_file.file_path
            ):
                raise PullRequestWorkflowError(
                    "Approved diff contains an unsafe file path"
                )
            path = worktree.joinpath(*relative.parts)
            try:
                cursor = worktree
                for part in relative.parts:
                    cursor = cursor / part
                    if cursor.is_symlink():
                        raise ValueError("symlink paths are not publishable")
                resolved = path.resolve(strict=True)
                resolved.relative_to(worktree)
                if path.is_symlink() or not path.is_file():
                    raise ValueError("not a regular file")
                content = path.read_bytes()
                mode = self.git.get_tracked_file_mode(
                    worktree, plan.source_commit, changed_file.file_path
                )
            except (OSError, RuntimeError, ValueError, GitError) as exc:
                raise PullRequestWorkflowError(
                    "Could not safely read an approved changed file"
                ) from exc
            if hashlib.sha256(content).hexdigest() != changed_file.after_sha256:
                raise PullRequestWorkflowError(
                    "Changed file content does not match the approved report"
                )
            file_bytes[changed_file.file_path] = content
            file_modes[changed_file.file_path] = mode
        if set(file_bytes) != expected_paths:
            raise PullRequestWorkflowError(
                "Approved file list does not match the worktree diff"
            )
        return worktree, file_bytes, file_modes

    @staticmethod
    def _ci_state(payload: dict[str, Any]) -> str:
        checks_payload = payload.get("check_runs", {})
        statuses_payload = payload.get("commit_status", {})
        checks = (
            checks_payload.get("check_runs", [])
            if isinstance(checks_payload, dict)
            else []
        )
        statuses = (
            statuses_payload.get("statuses", [])
            if isinstance(statuses_payload, dict)
            else []
        )
        conclusions = [
            item.get("conclusion") or item.get("status")
            for item in checks
            if isinstance(item, dict)
        ] + [
            item.get("state")
            for item in statuses
            if isinstance(item, dict)
        ]
        if any(
            value in {"failure", "error", "cancelled", "timed_out", "action_required"}
            for value in conclusions
        ):
            return "failure"
        if not conclusions or any(
            value in {"queued", "in_progress", "pending"}
            for value in conclusions
        ):
            return "pending"
        if all(value == "success" for value in conclusions):
            return "success"
        return "unknown"

    @staticmethod
    def _pull_request_description(
        plan: FixPlan,
        change: CodeChangeReport,
        tests: TestReport,
        issue: BacklogIssueBundle | None,
    ) -> str:
        files = "\n".join(
            f"- `{file.file_path}`" for file in change.changed_files
        )
        lines = [
            f"## Fix for {plan.bug_id}",
            "",
            f"Plan: `{plan.plan_id}` (version {plan.plan_version})",
            f"Change report: `{change.code_change_id}`",
            f"Approved diff SHA-256: `{change.diff_sha256}`",
            f"Test run: `{tests.test_run_id}` ({tests.overall_status})",
            "",
            "### Changed files",
            files,
        ]
        if issue is not None:
            lines.extend([
                "",
                f"Backlog issue: [{issue.issue_key}]({issue.issue_url})",
            ])
        return "\n".join(lines)

    def create_pull_request(
        self, request: CreatePullRequestRequest
    ) -> PullRequestReport:
        plan, change, tests, _approval = self._load_artifacts(request)
        if request.base_branch == f"fix/{request.bug_id}":
            raise PullRequestWorkflowError(
                "Feature branch cannot target itself"
            )
        report_name = (
            f"pr-{plan.plan_id}-v{plan.plan_version}.json"
        )
        with self.artifacts.lock("pull-requests", request.bug_id):
            saved_path = self.artifacts.artifact_path(
                "pull-requests", request.bug_id, report_name
            )
            if saved_path.exists():
                saved = PullRequestReport.model_validate(
                    self.artifacts.read_json(saved_path)
                )
                if (
                    saved.repository != request.repository
                    or saved.base_branch != request.base_branch
                    or saved.diff_sha256 != change.diff_sha256
                    or saved.workflow_id != request.workflow_id
                    or saved.backlog_issue_id_or_key
                    != request.backlog_issue_id_or_key
                ):
                    raise PullRequestWorkflowError(
                        "A pull request already exists for a different request"
                    )
                return saved

            worktree, file_bytes, file_modes = self._verify_worktree(
                request, plan, change, tests
            )
            self._verify_github_remote(worktree, request.repository)
            if request.backlog_issue_id_or_key and self.backlog is None:
                raise BacklogConfigurationError(
                    "Backlog integration is required to link this issue"
                )
            issue = (
                self.backlog.get_issue(request.backlog_issue_id_or_key)
                if request.backlog_issue_id_or_key and self.backlog
                else None
            )
            try:
                client = self.github_client_factory(self.config)
                with client:
                    repository_info = client.get_repository(
                        request.repository
                    )
                    permissions = repository_info.get("permissions")
                    if (
                        not isinstance(permissions, dict)
                        or permissions.get("push") is not True
                    ):
                        raise GitHubPermissionError(
                            "GitHub token must have Contents write permission"
                        )
                    base_branch = client.get_branch(
                        request.repository, request.base_branch
                    )
                    base_sha = (
                        base_branch.get("commit", {}).get("sha")
                        if isinstance(base_branch.get("commit"), dict)
                        else None
                    )
                    if not isinstance(base_sha, str) or not _SHA.fullmatch(base_sha):
                        raise GitHubAPIError(
                            "GitHub base branch commit is invalid"
                        )
                    if base_sha != plan.source_commit:
                        raise PullRequestWorkflowError(
                            "GitHub base branch has moved since the plan was created"
                        )

                    base_commit = client.get_commit(
                        request.repository, base_sha
                    )
                    base_commit_data = base_commit.get("commit")
                    tree_data = (
                        base_commit_data.get("tree")
                        if isinstance(base_commit_data, dict)
                        else None
                    )
                    base_tree = (
                        tree_data.get("sha")
                        if isinstance(tree_data, dict)
                        else None
                    )
                    if not isinstance(base_tree, str):
                        raise GitHubAPIError(
                            "GitHub base tree metadata is invalid"
                        )

                    blob_shas: dict[str, str] = {}
                    tree_entries: list[dict[str, str]] = []
                    for file_path in sorted(file_bytes):
                        blob = client._create_blob(
                            request.repository, file_bytes[file_path]
                        )
                        blob_sha = blob.get("sha")
                        if not isinstance(blob_sha, str) or not _SHA.fullmatch(blob_sha):
                            raise GitHubAPIError(
                                "GitHub did not return a valid blob SHA"
                            )
                        blob_shas[file_path] = blob_sha
                        tree_entries.append({
                            "path": file_path,
                            "mode": file_modes[file_path],
                            "type": "blob",
                            "sha": blob_sha,
                        })

                    tree = client._create_tree(
                        request.repository, base_tree, tree_entries
                    )
                    tree_sha = tree.get("sha")
                    if not isinstance(tree_sha, str) or not _SHA.fullmatch(tree_sha):
                        raise GitHubAPIError(
                            "GitHub did not return a valid tree SHA"
                        )
                    commit_time = change.generated_at.astimezone(
                        timezone.utc
                    ).isoformat().replace("+00:00", "Z")
                    identity = {
                        "name": self.config.github_commit_name,
                        "email": self.config.github_commit_email,
                        "date": commit_time,
                    }
                    commit = client._create_commit(
                        request.repository,
                        message=(
                            f"fix: {plan.bug_id}\n\n"
                            f"Plan {plan.plan_id} v{plan.plan_version}; "
                            f"approved diff {change.diff_sha256}"
                        ),
                        tree=tree_sha,
                        parent=base_sha,
                        author=identity,
                        committer=identity,
                    )
                    commit_sha = commit.get("sha")
                    parents = commit.get("parents")
                    if (
                        not isinstance(commit_sha, str)
                        or not _SHA.fullmatch(commit_sha)
                        or not isinstance(parents, list)
                        or not parents
                        or parents[0].get("sha") != base_sha
                    ):
                        raise GitHubAPIError(
                            "GitHub commit does not match the approved base"
                        )
                    branch_name = f"fix/{request.bug_id}"
                    comparison = client.compare_commits(
                        request.repository, base_sha, commit_sha
                    )
                    remote_files = comparison.get("files")
                    if not isinstance(remote_files, list):
                        raise GitHubAPIError(
                            "GitHub commit comparison has no file list"
                        )
                    remote_by_path = {
                        item.get("filename"): item
                        for item in remote_files
                        if isinstance(item, dict)
                    }
                    if set(remote_by_path) != set(blob_shas):
                        raise PullRequestWorkflowError(
                            "Committed GitHub diff has different changed paths"
                        )
                    if any(
                        remote_by_path[file_path].get("sha") != blob_sha
                        for file_path, blob_sha in blob_shas.items()
                    ):
                        raise PullRequestWorkflowError(
                            "Committed GitHub file content differs from the approved report"
                        )
                    recovering = False
                    try:
                        branch_result = client._create_branch_ref(
                            request.repository, branch_name, commit_sha
                        )
                        # The client returns branch metadata (rather than a new
                        # git ref) when an identical branch already exists.
                        recovering = (
                            isinstance(branch_result, dict)
                            and isinstance(branch_result.get("commit"), dict)
                            and branch_result["commit"].get("sha") == commit_sha
                        )
                    except GitHubAPIError as branch_error:
                        # The previous attempt may have published the branch but
                        # failed before persisting the local PR artifact.
                        try:
                            remote_branch = client.get_branch(
                                request.repository, branch_name
                            )
                        except GitHubAPIError:
                            raise branch_error
                        remote_sha = (
                            remote_branch.get("commit", {}).get("sha")
                            if isinstance(remote_branch.get("commit"), dict)
                            else None
                        )
                        if not isinstance(remote_sha, str) or not _SHA.fullmatch(remote_sha):
                            raise PullRequestWorkflowError(
                                "Cannot verify the remote branch commit"
                            ) from branch_error
                        remote_commit = client.get_commit(request.repository, remote_sha)
                        remote_data = remote_commit.get("commit")
                        remote_tree = (
                            remote_data.get("tree")
                            if isinstance(remote_data, dict) else None
                        )
                        remote_parents = remote_commit.get("parents")
                        if (
                            not isinstance(remote_tree, dict)
                            or remote_tree.get("sha") != tree_sha
                            or not isinstance(remote_parents, list)
                            or len(remote_parents) != 1
                            or not isinstance(remote_parents[0], dict)
                            or remote_parents[0].get("sha") != base_sha
                        ):
                            raise PullRequestWorkflowError(
                                "Existing remote branch does not match the approved commit"
                            ) from branch_error
                        remote_comparison = client.compare_commits(
                            request.repository, base_sha, remote_sha
                        )
                        remote_files = remote_comparison.get("files")
                        if (
                            not isinstance(remote_files, list)
                            or len(remote_files) != len(blob_shas)
                            or any(
                                not isinstance(item, dict)
                                or item.get("filename") not in blob_shas
                                or item.get("sha") != blob_shas[item["filename"]]
                                for item in remote_files
                            )
                        ):
                            raise PullRequestWorkflowError(
                                "Existing remote branch differs from the approved files"
                            ) from branch_error
                        commit_sha = remote_sha
                        recovering = True

                    description = self._pull_request_description(
                        plan, change, tests, issue
                    )
                    existing_prs = (
                        client.list_pull_requests(
                            request.repository,
                            state="all",
                            head=f"{request.repository.split('/', 1)[0]}:{branch_name}",
                            base=request.base_branch,
                        )
                        if recovering else []
                    )
                    if len(existing_prs) > 1:
                        raise PullRequestWorkflowError(
                            "Multiple remote pull requests match the approved branch"
                        )
                    if existing_prs:
                        pull_request = existing_prs[0]
                        head = pull_request.get("head")
                        base = pull_request.get("base")
                        if (
                            pull_request.get("state") != "open"
                            or pull_request.get("title") != f"Fix: {plan.bug_id}"
                            or pull_request.get("body") != description
                            or not isinstance(head, dict)
                            or head.get("ref") != branch_name
                            or head.get("sha") != commit_sha
                            or not isinstance(head.get("repo"), dict)
                            or head["repo"].get("full_name") != request.repository
                            or not isinstance(base, dict)
                            or base.get("ref") != request.base_branch
                            or not isinstance(base.get("repo"), dict)
                            or base["repo"].get("full_name") != request.repository
                        ):
                            raise PullRequestWorkflowError(
                                "Existing remote pull request does not match the approved request"
                            )
                    else:
                        pull_request = client.create_pull_request(
                            request.repository,
                            title=f"Fix: {plan.bug_id}",
                            body=description,
                            head=branch_name,
                            base=request.base_branch,
                        )
                    ci_payload = client.get_ci_status(
                        request.repository, commit_sha
                    )
            except (
                BacklogAPIError,
                BacklogConfigurationError,
                GitHubAPIError,
                GitHubPermissionError,
                PullRequestWorkflowError,
            ):
                raise

            try:
                report = PullRequestReport(
                    pull_request_id=pull_request["id"],
                    number=pull_request["number"],
                    url=pull_request["html_url"],
                    repository=request.repository,
                    branch_name=branch_name,
                    base_branch=request.base_branch,
                    base_sha=base_sha,
                    commit_sha=commit_sha,
                    bug_id=plan.bug_id,
                    plan_id=plan.plan_id,
                    plan_version=plan.plan_version,
                    code_change_id=change.code_change_id,
                    diff_sha256=change.diff_sha256,
                    test_run_id=tests.test_run_id,
                    workflow_id=request.workflow_id,
                    backlog_issue_id_or_key=request.backlog_issue_id_or_key,
                    backlog_issue_id=issue.issue_id if issue else None,
                    backlog_issue_key=issue.issue_key if issue else None,
                    backlog_issue_url=issue.issue_url if issue else None,
                    ci_status=ci_payload,
                    created_at=datetime.now(timezone.utc),
                )
            except (KeyError, ValidationError) as exc:
                raise GitHubAPIError(
                    "GitHub pull request response failed validation"
                ) from exc
            self.artifacts.write_json(
                "pull-requests",
                request.bug_id,
                report_name,
                report.model_dump(mode="json"),
            )
            logger.info(
                "Created or reused GitHub pull request %s for bug %s",
                report.number,
                request.bug_id,
            )
            return report

    def refresh_ci(
        self, bug_id: str, plan_id: str | None = None
    ) -> PullRequestCIStatus:
        try:
            report_paths = self.artifacts.files("pull-requests", bug_id)
            if plan_id:
                report_paths = [
                    path
                    for path in report_paths
                    if path.name.startswith(f"pr-{plan_id}-v")
                ]
            if not report_paths:
                raise ArtifactStoreError("No pull request report exists")
            report_path = max(
                (path for path in report_paths if path.exists()),
                key=lambda item: item.stat().st_mtime_ns,
            )
            report = PullRequestReport.model_validate(
                self.artifacts.read_json(report_path)
            )
        except (ArtifactStoreError, ValueError) as exc:
            raise PullRequestWorkflowError(
                "Pull request report is unavailable"
            ) from exc

        client = self.github_client_factory(self.config)
        with client:
            payload = client.get_ci_status(
                report.repository, report.commit_sha
            )
        checks_payload = payload.get("check_runs", {})
        statuses_payload = payload.get("commit_status", {})
        checks = (
            checks_payload.get("check_runs", [])
            if isinstance(checks_payload, dict)
            else []
        )
        statuses = (
            statuses_payload.get("statuses", [])
            if isinstance(statuses_payload, dict)
            else []
        )
        ci = PullRequestCIStatus(
            repository=report.repository,
            pull_request_number=report.number,
            commit_sha=report.commit_sha,
            state=self._ci_state(payload),
            check_runs=checks,
            commit_statuses=statuses,
            observed_at=datetime.now(timezone.utc),
        )
        report.ci_status = payload
        self.artifacts.write_json(
            "pull-requests",
            bug_id,
            report_path.name,
            report.model_dump(mode="json"),
        )
        return ci
