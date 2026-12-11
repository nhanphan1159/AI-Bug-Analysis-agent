from pathlib import Path
from typing import Any

from pydantic import Field

from app.agents.approval_agent import ApprovalAgent
from app.schemas.bug_report import StrictModel
from app.schemas.fix_plan import FixPlan
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.git_service import GitService
from app.services.worktree_service import WorktreeService


class ExecutionAuthorizationResult(StrictModel):
    authorized: bool
    failed_checks: list[str] = Field(default_factory=list)
    reason: str | None = None
    plan_id: str | None = None
    plan_version: int | None = None


def authorize_m3_execution(
    *,
    bug_id: str,
    plan_id: str,
    worktree_path: Path | str,
    artifacts: FixArtifactStore,
    worktrees: WorktreeService,
    git: GitService,
    approvals: ApprovalAgent,
    require_plan_approval: bool = True,
) -> tuple[ExecutionAuthorizationResult, FixPlan | None, dict[str, Any] | None]:
    """Centralized backend authorization gate for M2 -> M3 code modification."""
    failed: list[str] = []

    try:
        plan_path = artifacts.plan_path(bug_id, plan_id)
        plan = FixPlan.model_validate(artifacts.read_json(plan_path))
        latest_plan = FixPlan.model_validate(
            artifacts.read_json(artifacts.latest_plan_path(bug_id))
        )
    except (ArtifactStoreError, Exception) as exc:
        return (
            ExecutionAuthorizationResult(
                authorized=False,
                failed_checks=["fix_plan_exists_and_valid"],
                reason=f"Fix plan does not exist or is invalid: {exc}",
            ),
            None,
            None,
        )

    if latest_plan.plan_id != plan.plan_id:
        failed.append("plan_not_stale: Fix plan is stale")
    if plan.bug_id != bug_id or plan.plan_id != plan_id:
        failed.append("plan_bug_match: Fix plan does not belong to the requested bug")

    if (
        plan.root_cause_verification.status != "supported"
        or not plan.root_cause_verification.evidence_ids
    ):
        failed.append(
            "root_cause_verified: Root cause verification is not supported with evidence"
        )

    if any(q.blocking for q in plan.unresolved_questions):
        failed.append(
            "no_blocking_questions: Blocking unresolved questions remain"
        )

    if plan.business_rule_validation.status not in {
        "verified",
        "confirmed",
        "not_required",
    }:
        failed.append(
            "business_rule_confirmed: A verified business rule is required before code modification"
        )

    if not plan.files_to_modify:
        failed.append(
            "files_authorized: Approved fix plan does not authorize file changes"
        )

    if require_plan_approval:
        approval = approvals.get_plan_approval(plan)
        if (
            approval is None
            or not approval.valid
            or approval.decision != "approved"
        ):
            failed.append(
                "plan_approved: Fix plan has not been approved by a human"
            )
        elif approval.plan_version != plan.plan_version:
            failed.append(
                "plan_version_match: Approved plan version does not match current plan version"
            )
    elif plan.status != "awaiting_human_review":
        failed.append(
            "plan_eligible: Plan is not eligible for automatic application"
        )

    metadata: dict[str, Any] | None = None
    try:
        metadata = worktrees.inspect_managed_worktree_by_path(worktree_path, bug_id)
        worktree = Path(metadata["worktree_path"])
        artifacts.ensure_outside(worktree)
        if (
            Path(plan.worktree_path).resolve() != worktree
            or plan.repository != metadata["repository"]
            or plan.branch_name != metadata["branch_name"]
            or plan.source_commit != metadata["base_commit"]
        ):
            failed.append(
                "worktree_context_match: Fix plan does not match the managed worktree"
            )
        if git.get_current_commit(worktree) != plan.source_commit:
            failed.append("source_commit_match: Worktree commit does not match plan source commit")
        if git.get_worktree_status(worktree):
            failed.append("worktree_clean: Code modification requires a clean worktree")
    except Exception as exc:
        failed.append(f"worktree_valid: {exc}")

    if failed:
        return (
            ExecutionAuthorizationResult(
                authorized=False,
                failed_checks=failed,
                reason="; ".join(failed),
                plan_id=plan.plan_id,
                plan_version=plan.plan_version,
            ),
            plan,
            metadata,
        )

    return (
        ExecutionAuthorizationResult(
            authorized=True,
            failed_checks=[],
            plan_id=plan.plan_id,
            plan_version=plan.plan_version,
        ),
        plan,
        metadata,
    )
