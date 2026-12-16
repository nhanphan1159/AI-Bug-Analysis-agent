from app.agents.approval_agent import ApprovalAgent
from app.config import Settings, settings
from app.schemas.fix_plan import FixPlan
from app.schemas.phase3 import (
    ApplyCodeResult,
    CodeChangeReport,
    TestReport,
    WorkflowStatusResponse,
)
from app.services.fix_artifact_store import FixArtifactStore


class Phase3WorkflowService:
    def __init__(
        self,
        config: Settings = settings,
        approvals: ApprovalAgent | None = None,
    ):
        self.artifacts = FixArtifactStore(config.workspace_dir)
        self.approvals = approvals or ApprovalAgent(config)

    def get_status(self, bug_id: str) -> WorkflowStatusResponse:
        plan_paths = self.artifacts.files("fix-plans", bug_id)
        if not plan_paths:
            return WorkflowStatusResponse(
                bug_id=bug_id,
                status="needs_input",
                test_only=False,
                details=["No fix plan has been generated."],
            )
        plan_path = max(
            plan_paths,
            key=lambda path: int(
                self.artifacts.read_json(path).get("plan_version", 0)
            ),
        )
        plan = FixPlan.model_validate(self.artifacts.read_json(plan_path))
        details: list[str] = []
        plan_approval = self.approvals.get_plan_approval(plan)
        if plan_approval is not None and plan_approval.valid:
            if plan_approval.decision == "rejected":
                return WorkflowStatusResponse(
                    bug_id=bug_id,
                    status="rejected",
                    plan_id=plan.plan_id,
                    plan_version=plan.plan_version,
                    test_only=plan.business_rule_validation.test_only,
                    details=["The fix plan was rejected by a human reviewer."],
                )
            if plan_approval.decision == "changes_requested":
                return WorkflowStatusResponse(
                    bug_id=bug_id,
                    status="needs_review",
                    plan_id=plan.plan_id,
                    plan_version=plan.plan_version,
                    test_only=plan.business_rule_validation.test_only,
                    details=["A reviewer requested changes to the fix plan."],
                )

        status = plan.status
        if (
            plan_approval is not None
            and plan_approval.valid
            and plan_approval.decision == "approved"
        ):
            status = "plan_approved"
        code_change_id = None
        test_run_id = None
        change_paths = self.artifacts.files("code-changes", bug_id)
        if change_paths:
            change_path = max(change_paths, key=lambda path: path.stat().st_mtime_ns)
            change = CodeChangeReport.model_validate(
                self.artifacts.read_json(change_path)
            )
            if change.plan_id == plan.plan_id and change.status == "applied":
                code_change_id = change.code_change_id
                status = "code_modified"
                if (
                    plan_approval is not None
                    and plan_approval.valid
                    and plan_approval.decision == "approved"
                ):
                    test_paths = self.artifacts.files("tests", bug_id)
                    if test_paths:
                        test_path = max(
                            test_paths,
                            key=lambda path: path.stat().st_mtime_ns,
                        )
                        test_report = TestReport.model_validate(
                            self.artifacts.read_json(test_path)
                        )
                        if test_report.code_change_id == change.code_change_id:
                            test_run_id = test_report.test_run_id
                            if test_report.overall_status == "passed":
                                status = "awaiting_final_approval"
                            else:
                                status = "blocked"
                                details.extend(test_report.skipped_tests)
                                details.extend(test_report.failed_tests)
                            final_approval = self.approvals.latest_final_approval(
                                bug_id
                            )
                            if final_approval is not None and final_approval.valid:
                                if final_approval.decision == "approved":
                                    apply_paths = self.artifacts.files("applies", bug_id)
                                    matching_applies = [
                                        ApplyCodeResult.model_validate(
                                            self.artifacts.read_json(path)
                                        )
                                        for path in apply_paths
                                    ]
                                    matching_applies = [
                                        item
                                        for item in matching_applies
                                        if item.code_change_id == change.code_change_id
                                        and item.plan_id == plan.plan_id
                                    ]
                                    if matching_applies:
                                        latest_apply = max(
                                            matching_applies,
                                            key=lambda item: (
                                                item.applied_at.isoformat()
                                                if item.applied_at
                                                else "",
                                                item.apply_id,
                                            ),
                                        )
                                        status = latest_apply.apply_status
                                        if latest_apply.error_details:
                                            details.append(latest_apply.error_details)
                                    elif plan.business_rule_validation.test_only:
                                        status = "test_only_completed"
                                    else:
                                        status = "approved"
                                elif final_approval.decision == "rejected":
                                    status = "rejected"
                                else:
                                    status = "needs_review"
                        else:
                            details.append(
                                "Latest test report does not match the current code change."
                            )
                    else:
                        details.append("Tests have not been run.")
        elif (
            plan_approval is not None
            and plan_approval.valid
            and plan_approval.decision == "approved"
        ):
            status = "plan_approved"

        if plan.business_rule_validation.test_only:
            details.append(
                "This workflow uses a test-only business rule, not an official requirement."
            )
        return WorkflowStatusResponse(
            bug_id=bug_id,
            status=status,
            plan_id=plan.plan_id,
            plan_version=plan.plan_version,
            code_change_id=code_change_id,
            test_run_id=test_run_id,
            test_only=plan.business_rule_validation.test_only,
            details=details,
        )
