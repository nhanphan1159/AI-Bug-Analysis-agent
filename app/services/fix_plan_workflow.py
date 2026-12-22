from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.config import Settings, settings
from app.schemas.fix_plan import BusinessRuleValidation, FixPlan
from app.schemas.phase3 import BusinessRuleInputRequest
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.worktree_service import WorktreeService
from app.services.workflow_state_machine import require_action


class FixPlanWorkflowError(RuntimeError):
    """A fix-plan workflow action is not valid for the current plan."""


class FixPlanWorkflowService:
    def __init__(
        self,
        config: Settings = settings,
        worktrees: WorktreeService | None = None,
    ):
        self.config = config
        self.worktrees = worktrees or WorktreeService(config.worktree_root)
        self.artifacts = FixArtifactStore(config.workspace_dir)

    def provide_business_rule(
        self,
        bug_id: str,
        plan_id: str,
        request: BusinessRuleInputRequest,
    ) -> FixPlan:
        try:
            plan_path = self.artifacts.plan_path(bug_id, plan_id)
            plan = FixPlan.model_validate(
                self.artifacts.read_json(plan_path)
            )
            latest = FixPlan.model_validate(
                self.artifacts.read_json(
                    self.artifacts.latest_plan_path(bug_id)
                )
            )
        except ArtifactStoreError as exc:
            raise FixPlanWorkflowError("Fix plan does not exist") from exc
        if plan.plan_id != latest.plan_id:
            raise FixPlanWorkflowError("Business rule input references a stale plan")
        if (
            plan.status != "needs_input"
            or plan.business_rule_validation.status != "needs_input"
        ):
            raise FixPlanWorkflowError(
                "The plan is not waiting for business-rule clarification"
            )
        require_action(plan.status, "provide_business_rule")
        metadata = self.worktrees.inspect_managed_worktree_by_path(
            plan.worktree_path, bug_id
        )
        worktree = Path(metadata["worktree_path"])
        try:
            self.artifacts.ensure_outside(worktree)
        except ArtifactStoreError as exc:
            raise FixPlanWorkflowError(
                "Fix plan artifacts must be saved outside the worktree"
            ) from exc
        if (
            self.worktrees.git.get_current_commit(worktree) != plan.source_commit
            or self.worktrees.git.get_worktree_status(worktree)
        ):
            raise FixPlanWorkflowError(
                "Business rules can only be recorded against the unchanged base worktree"
            )
        source = "test_fixture" if request.test_only else "human_input"
        confirmed_at = datetime.now(timezone.utc)
        with self.artifacts.lock("fix-plans", bug_id):
            latest = FixPlan.model_validate(
                self.artifacts.read_json(
                    self.artifacts.latest_plan_path(bug_id)
                )
            )
            if latest.plan_id != plan.plan_id:
                raise FixPlanWorkflowError(
                    "Business rule input references a stale plan"
                )
            version = max(
                (
                    int(self.artifacts.read_json(path).get("plan_version", 0))
                    for path in self.artifacts.files("fix-plans", bug_id)
                ),
                default=0,
            ) + 1
            business_rule = BusinessRuleValidation(
                status="verified",
                required=True,
                rule=request.rule.strip(),
                source=source,
                reviewer=request.reviewer.strip(),
                confirmed_at=confirmed_at,
                related_plan_version=version,
                test_only=request.test_only,
                clarification_question=(
                    plan.business_rule_validation.clarification_question
                ),
            )
            remaining_questions = [
                q.model_dump(mode="json")
                for q in plan.unresolved_questions
                if q.question != plan.business_rule_validation.clarification_question
            ]
            updated_strategy = list(dict.fromkeys([
                *plan.implementation_strategy,
                f"Apply confirmed business rule: {request.rule.strip()}",
            ]))
            approval_ready = (
                plan.root_cause_verification.status == "supported"
                and plan.root_cause_verification.confidence_level == "high"
                and bool(plan.root_cause_verification.evidence_ids)
                and bool(plan.files_to_modify)
                and not remaining_questions
            )
            revised = FixPlan.model_validate({
                **plan.model_dump(mode="json"),
                "plan_id": str(uuid4()),
                "plan_version": version,
                "status": (
                    "awaiting_human_review" if approval_ready else "needs_review"
                ),
                "business_rule_validation": business_rule.model_dump(mode="json"),
                "unresolved_questions": remaining_questions,
                "implementation_strategy": updated_strategy,
                "uncertainties": list(dict.fromkeys([
                    *plan.uncertainties,
                    *(
                        ["The supplied business rule is test-only and is not an official requirement."]
                        if request.test_only
                        else []
                    ),
                ])),
                "generated_at": confirmed_at,
            })
            if not revised.business_rule_validation.rule:
                raise FixPlanWorkflowError("Business rule must not be blank")
            self.artifacts.write_json(
                "fix-plans",
                bug_id,
                f"plan-v{version:03}.json",
                revised.model_dump(mode="json"),
            )
        return revised
