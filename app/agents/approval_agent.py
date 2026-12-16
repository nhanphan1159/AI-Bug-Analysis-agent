import hashlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.config import Settings, settings
from app.schemas.fix_plan import FixPlan
from app.schemas.phase3 import (
    ApprovalDecisionRequest,
    ApprovalRecord,
    CodeChangeReport,
    TestReport,
)
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.git_service import GitError
from app.services.worktree_service import WorktreeError, WorktreeService
from app.services.workflow_state_machine import (
    InvalidWorkflowTransition,
    require_action,
)


logger = logging.getLogger(__name__)


class ApprovalError(RuntimeError):
    """An approval cannot be recorded for the current workflow state."""


class ApprovalAgent:
    def __init__(
        self,
        config: Settings = settings,
        worktrees: WorktreeService | None = None,
    ):
        self.config = config
        self.worktrees = worktrees or WorktreeService(config.worktree_root)
        self.artifacts = FixArtifactStore(config.workspace_dir)

    def record_decision(
        self, request: ApprovalDecisionRequest
    ) -> ApprovalRecord:
        plan = self._load_plan(request.bug_id, request.plan_id)
        try:
            self.artifacts.ensure_outside(plan.worktree_path)
        except ArtifactStoreError as exc:
            raise ApprovalError(
                "Approval artifacts must be saved outside the worktree"
            ) from exc
        if plan.plan_version != request.plan_version:
            raise ApprovalError("Approval references a stale plan version")

        diff_sha256: str | None = None
        test_run_id: str | None = None
        code_change_id: str | None = None
        source_branch: str | None = None
        if request.stage == "plan":
            action = {
                "approved": "approve_plan",
                "rejected": "reject_plan",
                "changes_requested": "request_plan_changes",
            }[request.decision]
            try:
                require_action(plan.status, action)
            except InvalidWorkflowTransition as exc:
                raise ApprovalError(str(exc)) from exc
            if request.diff_sha256 is not None:
                raise ApprovalError(
                    "Plan approval must not reference a code diff"
                )
            if request.code_change_id is not None:
                raise ApprovalError(
                    "Plan approval must not reference a code_change_id"
                )
            if request.decision == "approved" and (
                plan.status != "awaiting_human_review"
                or plan.business_rule_validation.status != "verified"
                or plan.root_cause_verification.status != "supported"
                or plan.root_cause_verification.confidence_level != "high"
            ):
                raise ApprovalError(
                    "Plan is not eligible for human approval"
                )
            try:
                source_branch = self.worktrees.git.get_current_branch(
                    plan.repository
                )
            except GitError:
                source_branch = None
        else:
            change, test_report, diff_sha256 = self._load_final_review_state(plan)
            code_change_id = change.code_change_id
            action = {
                "approved": "approve_final",
                "rejected": "reject_final",
                "changes_requested": "request_final_changes",
            }[request.decision]
            status = (
                "awaiting_final_approval"
                if test_report.overall_status == "passed"
                else "blocked"
            )
            test_run_id = test_report.test_run_id
            if (
                request.code_change_id is not None
                and request.code_change_id != change.code_change_id
            ):
                raise ApprovalError(
                    "Approval code_change_id does not match the current code change"
                )
            if request.diff_sha256 != diff_sha256:
                raise ApprovalError(
                    "Approval diff does not match the current code change"
                )
            if (
                request.decision == "approved"
                and test_report.overall_status != "passed"
            ):
                raise ApprovalError(
                    "Final approval requires all required tests to pass"
                )
            try:
                require_action(status, action)
            except InvalidWorkflowTransition as exc:
                raise ApprovalError(str(exc)) from exc
            if change.plan_id != plan.plan_id:
                raise ApprovalError(
                    "Code change belongs to a different fix plan"
                )
            try:
                metadata = self.worktrees.inspect_managed_worktree_by_path(
                    plan.worktree_path, plan.bug_id
                )
                source_branch = metadata.get("source_branch") or (
                    self.worktrees.git.get_current_branch(plan.repository)
                )
            except (GitError, WorktreeError):
                source_branch = None

        plan_sha256 = self._plan_hash(plan)
        with self.artifacts.lock("approvals", request.bug_id):
            if self._has_conflicting_decision(
                request, diff_sha256, plan_sha256
            ):
                raise ApprovalError(
                    "A different decision already exists for this plan and code diff"
                )
            duplicate = self._is_duplicate(
                request, diff_sha256, plan_sha256
            )
            if duplicate:
                raise ApprovalError("Duplicate approval decision")
            record = ApprovalRecord(
                approval_id=str(uuid4()),
                bug_id=request.bug_id,
                plan_id=plan.plan_id,
                plan_version=plan.plan_version,
                stage=request.stage,
                decision=request.decision,
                reviewer=request.reviewer.strip(),
                plan_sha256=plan_sha256,
                code_change_id=code_change_id,
                worktree_path=plan.worktree_path,
                repository_path=plan.repository,
                source_branch=source_branch,
                diff_sha256=diff_sha256,
                comments=request.comments,
                test_run_id=test_run_id,
                test_only=plan.business_rule_validation.test_only,
                generated_at=datetime.now(timezone.utc),
            )
            self.artifacts.write_json(
                "approvals",
                request.bug_id,
                f"approval-{record.approval_id}.json",
                record.model_dump(mode="json"),
            )
        logger.info(
            "Recorded %s approval decision for bug %s",
            request.stage,
            request.bug_id,
        )
        return record

    def get_plan_approval(self, plan: FixPlan) -> ApprovalRecord | None:
        records = self._records(plan.bug_id, plan.plan_id, "plan")
        if not records:
            return None
        record = records[-1]
        if record.plan_sha256 != self._plan_hash(plan):
            return record.model_copy(update={"valid": False})
        return record

    def latest_final_approval(
        self, bug_id: str
    ) -> ApprovalRecord | None:
        plans = self.artifacts.files("fix-plans", bug_id)
        if not plans:
            return None
        latest_plan = max(
            plans,
            key=lambda path: int(
                self.artifacts.read_json(path).get("plan_version", 0)
            ),
        )
        plan = FixPlan.model_validate(self.artifacts.read_json(latest_plan))
        records = self._records(plan.bug_id, plan.plan_id, "final")
        if not records:
            return None
        record = records[-1]
        if record.plan_sha256 != self._plan_hash(plan):
            return record.model_copy(update={"valid": False})
        try:
            change, test_report, current_diff_hash = self._load_final_review_state(plan)
        except (ApprovalError, ArtifactStoreError, GitError):
            return record.model_copy(update={"valid": False})
        if (
            current_diff_hash != record.diff_sha256
            or test_report.test_run_id != record.test_run_id
            or (
                record.code_change_id is not None
                and record.code_change_id != change.code_change_id
            )
            or (
                record.worktree_path is not None
                and Path(record.worktree_path).resolve()
                != Path(plan.worktree_path).resolve()
            )
            or (
                record.repository_path is not None
                and Path(record.repository_path).resolve()
                != Path(plan.repository).resolve()
            )
        ):
            return record.model_copy(update={"valid": False})
        return record

    def approval_history(
        self, bug_id: str, plan_id: str
    ) -> list[ApprovalRecord]:
        try:
            plan = self._load_plan(bug_id, plan_id)
        except ApprovalError:
            plan_path = self.artifacts.plan_path(bug_id, plan_id)
            plan = FixPlan.model_validate(
                self.artifacts.read_json(plan_path)
            )
        history: list[ApprovalRecord] = []
        for record_path in self.artifacts.files("approvals", bug_id):
            record = ApprovalRecord.model_validate(
                self.artifacts.read_json(record_path)
            )
            if record.plan_id != plan_id:
                continue
            valid = record.plan_sha256 == self._plan_hash(plan)
            if record.stage == "final" and valid:
                try:
                    change, test_report, current_diff_hash = (
                        self._load_final_review_state(plan)
                    )
                    valid = (
                        current_diff_hash == record.diff_sha256
                        and test_report.test_run_id == record.test_run_id
                        and (
                            record.code_change_id is None
                            or record.code_change_id == change.code_change_id
                        )
                    )
                except (ApprovalError, ArtifactStoreError, GitError):
                    valid = False
            history.append(record.model_copy(update={"valid": valid}))
        return sorted(history, key=lambda item: item.generated_at)

    def _load_plan(self, bug_id: str, plan_id: str) -> FixPlan:
        try:
            path = self.artifacts.plan_path(bug_id, plan_id)
            plan = FixPlan.model_validate(self.artifacts.read_json(path))
            latest = FixPlan.model_validate(
                self.artifacts.read_json(
                    self.artifacts.latest_plan_path(bug_id)
                )
            )
        except ArtifactStoreError as exc:
            raise ApprovalError("Fix plan does not exist") from exc
        if latest.plan_id != plan.plan_id:
            raise ApprovalError("Approval references a stale fix plan")
        return plan

    def _load_final_review_state(
        self, plan: FixPlan
    ) -> tuple[CodeChangeReport, TestReport, str]:
        try:
            change_path = self.artifacts.latest_report_path(
                "code-changes", plan.bug_id
            )
            test_path = self.artifacts.latest_report_path("tests", plan.bug_id)
            change = CodeChangeReport.model_validate(
                self.artifacts.read_json(change_path)
            )
            test_report = TestReport.model_validate(
                self.artifacts.read_json(test_path)
            )
        except ArtifactStoreError as exc:
            raise ApprovalError(
                "A code change and test report are required for final approval"
            ) from exc
        if (
            change.plan_id != plan.plan_id
            or change.plan_version != plan.plan_version
            or test_report.plan_id != plan.plan_id
            or test_report.code_change_id != change.code_change_id
            or change.test_only != plan.business_rule_validation.test_only
            or test_report.test_only != plan.business_rule_validation.test_only
            or test_report.diff_sha256 != change.diff_sha256
        ):
            raise ApprovalError(
                "Final review artifacts do not match the approved plan"
            )
        try:
            metadata = self.worktrees.inspect_managed_worktree_by_path(
                plan.worktree_path, plan.bug_id
            )
            worktree = Path(metadata["worktree_path"])
            if self.worktrees.git.get_current_commit(worktree) != plan.source_commit:
                raise ApprovalError("Code change is based on a stale commit")
            status_lines = self.worktrees.git.get_worktree_status(
                worktree
            ).splitlines()
            expected_paths = {item.file_path for item in change.changed_files}
            if (
                any(line[:2] != " M" for line in status_lines)
                or {line[3:] for line in status_lines} != expected_paths
            ):
                raise ApprovalError(
                    "Worktree contains staged, untracked, or out-of-scope changes"
                )
            current_diff = self.worktrees.git.get_diff(worktree)
        except ApprovalError:
            raise
        except (OSError, GitError, WorktreeError) as exc:
            raise ApprovalError("Could not verify the current code diff") from exc
        current_hash = hashlib.sha256(current_diff.encode("utf-8")).hexdigest()
        if current_hash != change.diff_sha256:
            raise ApprovalError("Code changed after the recorded change report")
        return change, test_report, current_hash

    def _records(
        self, bug_id: str, plan_id: str, stage: str
    ) -> list[ApprovalRecord]:
        records: list[ApprovalRecord] = []
        for path in self.artifacts.files("approvals", bug_id):
            record = ApprovalRecord.model_validate(
                self.artifacts.read_json(path)
            )
            if (
                record.plan_id == plan_id
                and record.stage == stage
            ):
                records.append(record)
        return sorted(records, key=lambda item: item.generated_at)

    def _is_duplicate(
        self,
        request: ApprovalDecisionRequest,
        diff_sha256: str | None,
        plan_sha256: str,
    ) -> bool:
        return any(
            record.decision == request.decision
            and record.reviewer == request.reviewer.strip()
            and record.diff_sha256 == diff_sha256
            and record.plan_sha256 == plan_sha256
            for record in self._records(
                request.bug_id, request.plan_id, request.stage
            )
        )

    def _has_conflicting_decision(
        self,
        request: ApprovalDecisionRequest,
        diff_sha256: str | None,
        plan_sha256: str,
    ) -> bool:
        return any(
            record.plan_sha256 == plan_sha256
            and record.diff_sha256 == diff_sha256
            and record.decision != request.decision
            for record in self._records(
                request.bug_id, request.plan_id, request.stage
            )
        )

    @staticmethod
    def _plan_hash(plan: FixPlan) -> str:
        serialized = json.dumps(
            plan.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(serialized.encode("utf-8")).hexdigest()
