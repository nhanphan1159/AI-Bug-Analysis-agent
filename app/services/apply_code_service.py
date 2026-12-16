import hashlib
import logging
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from pydantic import ValidationError

from app.agents.approval_agent import ApprovalAgent
from app.config import Settings, settings
from app.schemas.fix_plan import FixPlan
from app.schemas.phase3 import (
    ApplyCodeRequest,
    ApplyCodeResult,
    ApprovalRecord,
    CodeChangeReport,
    TestReport,
)
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.git_service import (
    GitCommandError,
    GitError,
    GitService,
    GitUnavailableError,
    InvalidGitRepositoryError,
)
from app.services.workflow_state_machine import (
    InvalidWorkflowTransition,
    require_action,
)
from app.services.worktree_service import (
    WorktreeError,
    WorktreeNotFoundError,
    WorktreeService,
)


logger = logging.getLogger(__name__)


class ApplyCodeError(RuntimeError):
    """Base error for applying approved code changes to the original repository."""


class ApplyApprovalMissingError(ApplyCodeError):
    """No final approval exists for the requested code change."""


class ApplyApprovalError(ApplyCodeError):
    """Final approval is rejected, invalid, or does not match the code change."""


class ApplyDiffIntegrityError(ApplyCodeError):
    """The patch or diff SHA256 does not match the approved code change."""


class ApplyAlreadyAppliedError(ApplyCodeError):
    """The approved code change has already been applied."""


class ApplyRepositoryMissingError(ApplyCodeError):
    """The original repository does not exist or is not a valid Git repository."""


class ApplyWorktreeMissingError(ApplyCodeError):
    """The managed worktree does not exist."""


class ApplyGitConflictError(ApplyCodeError):
    """The original repository state conflicts with applying the approved patch."""


class ApplyOperationError(ApplyCodeError):
    """Applying or verifying the patch failed unexpectedly."""


class ApplyCodeService:
    """Safely apply human-approved worktree changes to the original repository."""

    def __init__(
        self,
        config: Settings = settings,
        worktrees: WorktreeService | None = None,
        approvals: ApprovalAgent | None = None,
    ):
        self.config = config
        self.worktrees = worktrees or WorktreeService(config.worktree_root)
        self.git: GitService = self.worktrees.git
        self.approvals = approvals or ApprovalAgent(config, self.worktrees)
        self.artifacts = FixArtifactStore(config.workspace_dir)

    def apply(self, request: ApplyCodeRequest) -> ApplyCodeResult:
        with self.artifacts.lock("applies", request.bug_id):
            return self._apply_locked(request)

    def get_latest_apply(self, bug_id: str) -> ApplyCodeResult | None:
        paths = self.artifacts.files("applies", bug_id)
        if not paths:
            return None
        latest_path = max(paths, key=lambda path: path.stat().st_mtime_ns)
        return ApplyCodeResult.model_validate(
            self.artifacts.read_json(latest_path)
        )

    def _apply_locked(self, request: ApplyCodeRequest) -> ApplyCodeResult:
        # Step 1: Load workflow data
        plan = self._load_plan(request.bug_id, request.plan_id)
        if (
            request.plan_version is not None
            and plan.plan_version != request.plan_version
        ):
            raise ApplyApprovalError(
                "Requested plan_version does not match the fix plan"
            )

        change = self._load_code_change(request, plan)
        test_report = self._load_test_report(plan, change)
        approval = self._load_final_approval(plan, change, test_report)

        # Step 2: Validate approval
        self._validate_approval(request, plan, change, test_report, approval)

        # Check already-applied in persisted apply records before touching Git
        existing = self.get_latest_apply(request.bug_id)
        if (
            existing is not None
            and existing.apply_status == "applied"
            and existing.code_change_id == change.code_change_id
            and existing.diff_sha256 == change.diff_sha256
        ):
            raise ApplyAlreadyAppliedError(
                "Approved code change has already been applied"
            )

        # Step 3: Validate diff integrity & worktree existence
        metadata, worktree = self._load_worktree_metadata(plan)
        patch_text = self._validate_diff_integrity(
            request, change, approval, worktree
        )

        # Step 4: Validate original Git repository
        repo_root, source_branch = self._validate_original_repository(
            request, plan, metadata, approval, patch_text, change
        )

        try:
            require_action("approved", "apply")
        except InvalidWorkflowTransition as exc:
            raise ApplyApprovalError(str(exc)) from exc

        apply_id = str(uuid4())
        expected_paths = sorted(item.file_path for item in change.changed_files)
        in_progress = ApplyCodeResult(
            apply_id=apply_id,
            bug_id=request.bug_id,
            approval_id=approval.approval_id,
            code_change_id=change.code_change_id,
            plan_id=plan.plan_id,
            plan_version=plan.plan_version,
            apply_status="applying",
            repository=str(repo_root),
            source_branch=source_branch,
            worktree_path=str(worktree),
            changed_files=expected_paths,
            diff_sha256=change.diff_sha256,
        )
        self._persist_result(in_progress)

        # Step 5: Apply approved changes safely (no commit, no push, no PR)
        try:
            if not self.git.check_patch(repo_root, patch_text):
                if self.git.check_patch(repo_root, patch_text, reverse=True):
                    raise ApplyAlreadyAppliedError(
                        "Approved patch is already applied in the original repository"
                    )
                raise ApplyGitConflictError(
                    "Approved patch does not apply cleanly to the original repository"
                )
            self.git.apply_patch(repo_root, patch_text)

            # Step 6: Verify applied changes in the original repository
            self._verify_applied_in_repository(repo_root, change)
        except ApplyAlreadyAppliedError as exc:
            self._persist_result(
                in_progress.model_copy(
                    update={"apply_status": "failed", "error_details": str(exc)}
                )
            )
            raise
        except (ApplyGitConflictError, ApplyOperationError) as exc:
            self._rollback_repository(repo_root, expected_paths)
            self._persist_result(
                in_progress.model_copy(
                    update={"apply_status": "failed", "error_details": str(exc)}
                )
            )
            raise
        except (GitError, OSError) as exc:
            self._rollback_repository(repo_root, expected_paths)
            message = f"Failed to apply approved patch: {exc}"
            self._persist_result(
                in_progress.model_copy(
                    update={"apply_status": "failed", "error_details": message}
                )
            )
            if isinstance(exc, GitCommandError):
                raise ApplyGitConflictError(message) from exc
            raise ApplyOperationError(message) from exc

        # Step 7: Persist Apply Result
        completed = in_progress.model_copy(
            update={
                "apply_status": "applied",
                "applied_at": datetime.now(timezone.utc),
                "error_details": None,
            }
        )
        self._persist_result(completed)
        logger.info(
            "Applied approved code change %s for bug %s to %s",
            change.code_change_id,
            request.bug_id,
            repo_root,
        )
        return completed

    def _load_plan(self, bug_id: str, plan_id: str) -> FixPlan:
        try:
            plan_path = self.artifacts.plan_path(bug_id, plan_id)
            plan = FixPlan.model_validate(self.artifacts.read_json(plan_path))
            latest = FixPlan.model_validate(
                self.artifacts.read_json(self.artifacts.latest_plan_path(bug_id))
            )
        except (ArtifactStoreError, ValidationError) as exc:
            raise ApplyApprovalError("Fix plan does not exist or is invalid") from exc
        if latest.plan_id != plan.plan_id:
            raise ApplyApprovalError("Requested fix plan is not the latest plan")
        return plan

    def _load_code_change(
        self, request: ApplyCodeRequest, plan: FixPlan
    ) -> CodeChangeReport:
        try:
            change_path = self.artifacts.latest_report_path(
                "code-changes", request.bug_id
            )
            change = CodeChangeReport.model_validate(
                self.artifacts.read_json(change_path)
            )
        except (ArtifactStoreError, ValidationError) as exc:
            raise ApplyApprovalError(
                "Code change report does not exist or is invalid"
            ) from exc
        if (
            change.bug_id != request.bug_id
            or change.plan_id != plan.plan_id
            or change.plan_version != plan.plan_version
            or change.status != "applied"
        ):
            raise ApplyApprovalError(
                "Code change does not match the requested bug or fix plan"
            )
        if (
            request.code_change_id is not None
            and change.code_change_id != request.code_change_id
        ):
            raise ApplyApprovalError(
                "Requested code_change_id does not match the current code change"
            )
        return change

    def _load_test_report(
        self, plan: FixPlan, change: CodeChangeReport
    ) -> TestReport:
        try:
            test_path = self.artifacts.latest_report_path("tests", plan.bug_id)
            test_report = TestReport.model_validate(
                self.artifacts.read_json(test_path)
            )
        except (ArtifactStoreError, ValidationError) as exc:
            raise ApplyApprovalError(
                "A passing test report is required before applying changes"
            ) from exc
        if (
            test_report.plan_id != plan.plan_id
            or test_report.plan_version != plan.plan_version
            or test_report.code_change_id != change.code_change_id
            or test_report.diff_sha256 != change.diff_sha256
        ):
            raise ApplyApprovalError(
                "Test report does not match the current code change"
            )
        return test_report

    def _load_final_approval(
        self,
        plan: FixPlan,
        change: CodeChangeReport,
        test_report: TestReport,
    ) -> ApprovalRecord:
        final_records: list[ApprovalRecord] = []
        for path in self.artifacts.files("approvals", plan.bug_id):
            record = ApprovalRecord.model_validate(self.artifacts.read_json(path))
            if record.stage == "final":
                final_records.append(record)
        if not final_records:
            raise ApplyApprovalMissingError(
                "No final human approval exists for this bug"
            )
        final_records.sort(key=lambda item: item.generated_at)
        matching_plan = [
            record
            for record in final_records
            if record.plan_id == plan.plan_id
            and record.plan_version == plan.plan_version
        ]
        if not matching_plan:
            raise ApplyApprovalError(
                "Final approval belongs to a different fix plan or version"
            )
        latest = matching_plan[-1]
        if (
            latest.code_change_id is not None
            and latest.code_change_id != change.code_change_id
        ):
            raise ApplyApprovalError(
                "Final approval is associated with a different code change"
            )
        if latest.test_run_id != test_report.test_run_id:
            raise ApplyApprovalError(
                "Final approval does not match the latest test run"
            )
        return latest

    def _validate_approval(
        self,
        request: ApplyCodeRequest,
        plan: FixPlan,
        change: CodeChangeReport,
        test_report: TestReport,
        approval: ApprovalRecord,
    ) -> None:
        if approval.bug_id != request.bug_id:
            raise ApplyApprovalError("Approval belongs to a different bug")
        if approval.stage != "final":
            raise ApplyApprovalError("Approval is not for the final stage")
        if approval.decision != "approved":
            raise ApplyApprovalError(
                f"Cannot apply changes with approval decision '{approval.decision}'"
            )
        if not approval.valid:
            raise ApplyApprovalError("Final approval is no longer valid")
        if approval.plan_sha256 != self.approvals._plan_hash(plan):
            raise ApplyApprovalError("Fix plan changed after approval")
        if test_report.overall_status != "passed":
            raise ApplyApprovalError(
                "All required tests must pass before applying changes"
            )
        if (
            approval.worktree_path is not None
            and Path(approval.worktree_path).resolve()
            != Path(plan.worktree_path).resolve()
        ):
            raise ApplyApprovalError(
                "Approval worktree_path does not match the fix plan"
            )
        if (
            approval.repository_path is not None
            and Path(approval.repository_path).resolve()
            != Path(plan.repository).resolve()
        ):
            raise ApplyApprovalError(
                "Approval repository_path does not match the fix plan"
            )

    def _load_worktree_metadata(self, plan: FixPlan) -> tuple[dict[str, str], Path]:
        try:
            metadata = self.worktrees.inspect_managed_worktree_by_path(
                plan.worktree_path, plan.bug_id
            )
        except WorktreeNotFoundError as exc:
            raise ApplyWorktreeMissingError(str(exc)) from exc
        except WorktreeError as exc:
            raise ApplyGitConflictError(str(exc)) from exc
        worktree = Path(metadata["worktree_path"])
        if (
            metadata.get("branch_name") != plan.branch_name
            or metadata.get("base_commit") != plan.source_commit
        ):
            raise ApplyGitConflictError(
                "Worktree metadata does not match the approved fix plan"
            )
        return metadata, worktree

    def _validate_diff_integrity(
        self,
        request: ApplyCodeRequest,
        change: CodeChangeReport,
        approval: ApprovalRecord,
        worktree: Path,
    ) -> str:
        patch_bytes = change.diff.encode("utf-8")
        computed_hash = hashlib.sha256(patch_bytes).hexdigest()
        if computed_hash != change.diff_sha256:
            raise ApplyDiffIntegrityError(
                "Recorded code change diff does not match its SHA256"
            )
        if approval.diff_sha256 != computed_hash:
            raise ApplyDiffIntegrityError(
                "Approved diff_sha256 does not match the generated patch"
            )
        if request.diff_sha256 is not None and request.diff_sha256 != computed_hash:
            raise ApplyDiffIntegrityError(
                "Requested diff_sha256 does not match the approved patch"
            )
        try:
            worktree_diff = self.git.get_diff(worktree)
            status_lines = self.git.get_worktree_status(worktree).splitlines()
        except GitError as exc:
            raise ApplyGitConflictError(
                "Could not read current diff from the managed worktree"
            ) from exc
        worktree_hash = hashlib.sha256(worktree_diff.encode("utf-8")).hexdigest()
        expected_paths = {item.file_path for item in change.changed_files}
        if (
            worktree_hash != computed_hash
            or worktree_diff != change.diff
            or any(line[:2] != " M" for line in status_lines)
            or {line[3:] for line in status_lines} != expected_paths
        ):
            raise ApplyDiffIntegrityError(
                "Worktree patch was modified after approval"
            )
        return change.diff

    def _validate_original_repository(
        self,
        request: ApplyCodeRequest,
        plan: FixPlan,
        metadata: dict[str, str],
        approval: ApprovalRecord,
        patch_text: str,
        change: CodeChangeReport,
    ) -> tuple[Path, str | None]:
        repo_input = Path(plan.repository)
        if not repo_input.exists() or not repo_input.is_dir():
            raise ApplyRepositoryMissingError(
                "Original repository directory does not exist"
            )
        try:
            repo_root = self.git.validate_repository(repo_input)
        except InvalidGitRepositoryError as exc:
            raise ApplyRepositoryMissingError(str(exc)) from exc
        except GitUnavailableError as exc:
            raise ApplyOperationError("Git is unavailable") from exc
        except GitError as exc:
            raise ApplyGitConflictError(str(exc)) from exc

        if Path(metadata["repository"]).resolve() != repo_root:
            raise ApplyGitConflictError(
                "Managed worktree does not belong to the original repository"
            )

        current_branch = self.git.get_current_branch(repo_root)
        expected_branch = (
            request.target_branch
            or approval.source_branch
            or (metadata.get("source_branch") or None)
        )
        if expected_branch is not None and current_branch != expected_branch:
            raise ApplyGitConflictError(
                f"Original repository is on branch '{current_branch}' "
                f"instead of expected '{expected_branch}'"
            )

        status_output = self.git.get_worktree_status(repo_root)
        if status_output.strip():
            # Check if the exact patch is already applied in the working tree
            if (
                not self.git.check_patch(repo_root, patch_text)
                and self.git.check_patch(repo_root, patch_text, reverse=True)
            ):
                current_diff_hash = hashlib.sha256(
                    self.git.get_diff(repo_root).encode("utf-8")
                ).hexdigest()
                if current_diff_hash == change.diff_sha256:
                    raise ApplyAlreadyAppliedError(
                        "Approved patch is already applied in the original repository"
                    )
            raise ApplyGitConflictError(
                "Original repository has uncommitted changes"
            )

        repo_head = self.git.get_current_commit(repo_root)
        if repo_head != plan.source_commit:
            if not self.git.is_ancestor(repo_root, plan.source_commit, repo_head):
                raise ApplyGitConflictError(
                    "Original repository has diverged from the recorded source commit"
                )
            if not self.git.check_patch(repo_root, patch_text):
                if self.git.check_patch(repo_root, patch_text, reverse=True):
                    raise ApplyAlreadyAppliedError(
                        "Approved patch is already applied in the original repository"
                    )
                raise ApplyGitConflictError(
                    "Original repository has incompatible changes since source commit"
                )

        return repo_root, current_branch

    def _verify_applied_in_repository(
        self, repo_root: Path, change: CodeChangeReport
    ) -> None:
        expected_paths = {item.file_path for item in change.changed_files}
        actual_paths = self.git.get_changed_paths(repo_root)
        if actual_paths != expected_paths:
            raise ApplyOperationError(
                "Post-apply verification failed: changed file list mismatch in original repository"
            )

        for changed_file in change.changed_files:
            relative = PurePosixPath(changed_file.file_path)
            if (
                relative.is_absolute()
                or not relative.parts
                or ".." in relative.parts
            ):
                raise ApplyOperationError("Changed file path is invalid")
            target = repo_root.joinpath(*relative.parts)
            if target.is_symlink() or not target.is_file():
                raise ApplyOperationError(
                    f"Applied file is missing in original repository: {changed_file.file_path}"
                )
            resolved = target.resolve(strict=True)
            resolved.relative_to(repo_root)
            actual_hash = hashlib.sha256(target.read_bytes()).hexdigest()
            if actual_hash != changed_file.after_sha256:
                raise ApplyOperationError(
                    f"Post-apply file hash mismatch for {changed_file.file_path}"
                )

        applied_diff = self.git.get_diff(repo_root)
        applied_hash = hashlib.sha256(applied_diff.encode("utf-8")).hexdigest()
        if applied_hash != change.diff_sha256:
            raise ApplyOperationError(
                "Post-apply diff hash in original repository does not match approved diff"
            )

    def _rollback_repository(
        self, repo_root: Path, file_paths: list[str]
    ) -> None:
        try:
            self.git.restore_paths(repo_root, file_paths)
        except GitError:
            logger.error("Could not roll back partial apply in %s", repo_root)

    def _persist_result(self, result: ApplyCodeResult) -> None:
        self.artifacts.write_json(
            "applies",
            result.bug_id,
            f"apply-{result.apply_id}.json",
            result.model_dump(mode="json"),
        )
