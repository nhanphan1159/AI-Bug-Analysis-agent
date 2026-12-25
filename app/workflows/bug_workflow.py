import hashlib
import json
import logging
import operator
import sqlite3
from contextlib import ExitStack
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Iterator, Literal, TypedDict, cast

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, RetryPolicy, interrupt
import psycopg
from app.agents.approval_agent import ApprovalAgent, ApprovalError
from app.agents.bug_agent import (
    enrich_bug_analysis_report,
    run_bug_analysis,
)
from app.agents.code_modification_agent import CodeModificationAgent
from app.agents.fix_planning_agent import FixPlanningAgent
from app.agents.testing_agent import TestingAgent
from app.config import Settings
from app.errors import ProviderError
from app.integrations.backlog import (
    BacklogAPIError,
    BacklogIntegrationService,
)
from app.integrations.github import GitHubAPIError
from app.schemas.bug_report import BugAnalysisReport
from app.schemas.code_intelligence import BugAnalysisReportV2
from app.schemas.fix_plan import FixPlan
from app.schemas.phase3 import (
    ApprovalDecisionRequest,
    ApprovalRecord,
    BusinessRuleInputRequest,
    CodeChangeReport,
    TestReport,
)
from app.schemas.collaboration import (
    CollaborationLog,
    CollaborationMessage,
)
from app.schemas.workflow import (
    BugWorkflowResumeRequest,
    BugWorkflowSnapshot,
    BugWorkflowStartRequest,
    WorkflowHistoryEvent,
)
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.fix_plan_workflow import FixPlanWorkflowService
from app.services.git_service import GitError
from app.services.pull_request_workflow import PullRequestService
from app.services.worktree_service import WorktreeService


logger = logging.getLogger(__name__)


class WorkflowError(RuntimeError):
    """A workflow could not be started or resumed safely."""


class WorkflowConfigurationError(WorkflowError):
    """Durable workflow storage is not configured correctly."""


class WorkflowNotFoundError(WorkflowError):
    """The requested workflow has no durable checkpoint."""


class WorkflowConflictError(WorkflowError):
    """A workflow ID was reused for different inputs."""


class WorkflowResumeError(WorkflowError):
    """A resume payload does not match the pending human decision."""


class BugWorkflowState(TypedDict, total=False):
    workflow_id: str
    bug_id: str
    title: str
    description: str
    repo_path: str
    video_path: str
    base_ref: str
    backlog_issue_id_or_key: str | None
    github_repository: str | None
    github_base_branch: str | None
    request_hash: str
    source_issue: dict[str, Any]
    root_cause_report: dict[str, Any]
    worktree: dict[str, str]
    fix_plan: dict[str, Any]
    plan_approval: dict[str, Any]
    code_change_report: dict[str, Any]
    test_report: dict[str, Any]
    final_approval: dict[str, Any]
    pull_request: dict[str, Any]
    ci_status: dict[str, Any]
    collaboration_messages: Annotated[list[dict[str, Any]], operator.add]
    repair_attempts: int
    repair_feedback: str
    status: str
    current_step: str
    paused_for: str | None
    error: str | None
    history: Annotated[list[dict[str, Any]], operator.add]


def _event(
    step: str,
    status: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return WorkflowHistoryEvent(
        step=step,
        status=status,
        occurred_at=datetime.now(timezone.utc).isoformat(),
        details=details or {},
    ).model_dump(mode="json")


class WorkflowNodes:
    def __init__(self, config: Settings):
        self.config = config
        self.artifacts = FixArtifactStore(config.workspace_dir)
        self.worktrees = WorktreeService(config.worktree_root)

    def backlog(self, state: BugWorkflowState) -> dict[str, Any]:
        result = BacklogIntegrationService(self.config).prepare_analysis_input(
            state["backlog_issue_id_or_key"], state["repo_path"]
        )
        return {
            "title": result.phase1_input.title,
            "description": result.phase1_input.description,
            "repo_path": result.phase1_input.repo_path,
            "source_issue": result.source_issue.model_dump(mode="json"),
            "current_step": "backlog",
            "history": [_event("backlog", "completed")],
        }

    def analysis(self, state: BugWorkflowState) -> dict[str, Any]:
        report = run_bug_analysis(
            title=state["title"],
            description=state["description"],
            video_path=Path(state["video_path"]),
            repo_path=Path(state["repo_path"]),
            config=self.config,
        )
        self.artifacts.write_json(
            "workflow-reports",
            state["bug_id"],
            f"root-cause-{state['workflow_id']}.json",
            report.model_dump(mode="json"),
        )
        return {
            "root_cause_report": report.model_dump(mode="json"),
            "current_step": "analysis",
            "history": [_event("analysis", "completed")],
        }

    def code_intelligence(self, state: BugWorkflowState) -> dict[str, Any]:
        report = BugAnalysisReport.model_validate(state["root_cause_report"])
        enriched = enrich_bug_analysis_report(
            report,
            state["title"],
            state["description"],
            Path(state["repo_path"]),
            config=self.config,
        )
        serialized = enriched.model_dump(mode="json")
        self.artifacts.write_json(
            "workflow-reports",
            state["bug_id"],
            f"root-cause-{state['workflow_id']}.json",
            serialized,
        )
        return {
            "root_cause_report": serialized,
            "current_step": "code_intelligence",
            "history": [_event("code_intelligence", "completed")],
        }

    def worktree(self, state: BugWorkflowState) -> dict[str, Any]:
        existing = self.worktrees.get_managed_worktree(
            state["repo_path"], state["bug_id"]
        )
        if existing is None:
            worktree = self.worktrees.create_worktree(
                state["bug_id"],
                state["repo_path"],
                base_ref=state["base_ref"],
            )
        else:
            expected_commit = self.worktrees.git.resolve_commit(
                state["repo_path"], state["base_ref"]
            )
            if existing["base_commit"] != expected_commit:
                raise WorkflowConflictError(
                    "Existing managed worktree uses a different base commit"
                )
            worktree = {**existing, "status": "reused"}
        return {
            "worktree": worktree,
            "current_step": "worktree",
            "history": [_event("worktree", worktree["status"])],
        }

    def fix_planning(self, state: BugWorkflowState) -> dict[str, Any]:
        report = BugAnalysisReportV2.model_validate(
            state["root_cause_report"]
        )
        plan, _path = FixPlanningAgent(
            self.config, worktrees=self.worktrees
        ).create_fix_plan(
            state["bug_id"],
            state["worktree"]["worktree_path"],
            report,
            workflow_id=state["workflow_id"],
        )
        return {
            "fix_plan": plan.model_dump(mode="json"),
            "current_step": "fix_planning",
            "status": plan.status,
            "history": [_event(
                "fix_planning",
                "completed",
                {"plan_id": plan.plan_id, "plan_version": plan.plan_version},
            )],
        }

    def business_rule(self, state: BugWorkflowState) -> dict[str, Any]:
        resumed = interrupt({
            "kind": "business_rule",
            "workflow_id": state["workflow_id"],
            "bug_id": state["bug_id"],
            "plan_id": state["fix_plan"]["plan_id"],
            "plan_version": state["fix_plan"]["plan_version"],
            "question": state["fix_plan"]["business_rule_validation"].get(
                "clarification_question"
            ),
        })
        reviewer = self.config.workflow_reviewer_id.strip()
        if not reviewer:
            raise WorkflowConfigurationError(
                "WORKFLOW_REVIEWER_ID is required to record human input"
            )
        request = BusinessRuleInputRequest(
            rule=resumed.get("rule", ""),
            reviewer=reviewer,
            test_only=bool(resumed.get("test_only", False)),
        )
        latest = FixPlan.model_validate(
            self.artifacts.read_json(
                self.artifacts.latest_plan_path(state["bug_id"])
            )
        )
        if (
            latest.workflow_id == state["workflow_id"]
            and latest.plan_id != state["fix_plan"]["plan_id"]
            and latest.business_rule_validation.status == "verified"
        ):
            revised = latest
        else:
            revised = FixPlanWorkflowService(
                self.config, self.worktrees
            ).provide_business_rule(
                state["bug_id"],
                state["fix_plan"]["plan_id"],
                request,
            )
        return {
            "fix_plan": revised.model_dump(mode="json"),
            "status": revised.status,
            "paused_for": None,
            "current_step": "business_rule",
            "history": [_event("business_rule", "completed")],
        }

    def business_rule_pending(self, state: BugWorkflowState) -> dict[str, Any]:
        return {
            "paused_for": "business_rule",
            "status": "awaiting_business_rule",
            "current_step": "business_rule",
            "history": [_event("business_rule", "paused")],
        }

    def plan_review_pending(self, state: BugWorkflowState) -> dict[str, Any]:
        return {
            "paused_for": "plan_approval",
            "status": "awaiting_plan_approval",
            "current_step": "plan_approval",
            "history": [_event("plan_approval", "paused")],
        }

    def plan_approval(self, state: BugWorkflowState) -> dict[str, Any]:
        resumed = interrupt({
            "kind": "plan_approval",
            "workflow_id": state["workflow_id"],
            "bug_id": state["bug_id"],
            "plan_id": state["fix_plan"]["plan_id"],
            "plan_version": state["fix_plan"]["plan_version"],
        })
        approval = self._record_approval(
            state,
            resumed,
            stage="plan",
        )
        status = (
            "plan_approved"
            if approval.decision == "approved"
            else "rejected"
            if approval.decision == "rejected"
            else "needs_review"
        )
        return {
            "plan_approval": approval.model_dump(mode="json"),
            "status": status,
            "paused_for": None,
            "current_step": "plan_approval",
            "history": [_event(
                "plan_approval", approval.decision
            )],
        }

    def code_modification(self, state: BugWorkflowState) -> dict[str, Any]:
        plan = FixPlan.model_validate(state["fix_plan"])
        try:
            existing_path = self.artifacts.latest_report_path(
                "code-changes", state["bug_id"]
            )
            existing = CodeChangeReport.model_validate(
                self.artifacts.read_json(existing_path)
            )
            worktree = Path(state["worktree"]["worktree_path"])
            current_diff = self.worktrees.git.get_diff(worktree)
            current_hash = hashlib.sha256(
                current_diff.encode("utf-8")
            ).hexdigest()
            status_lines = self.worktrees.git.get_worktree_status(
                worktree
            ).splitlines()
            expected_paths = {item.file_path for item in existing.changed_files}
            if (
                existing.plan_id == plan.plan_id
                and existing.plan_version == plan.plan_version
                and existing.status == "applied"
                and existing.diff_sha256 == current_hash
                and existing.diff == current_diff
                and {line[3:] for line in status_lines} == expected_paths
                and all(line[:2] == " M" for line in status_lines)
            ):
                change = existing
            else:
                change = CodeModificationAgent(
                    self.config, worktrees=self.worktrees
                ).modify(
                    state["bug_id"],
                    plan.plan_id,
                    state["worktree"]["worktree_path"],
                    failure_feedback=state.get("repair_feedback", ""),
                )
        except ArtifactStoreError:
            change = CodeModificationAgent(
                self.config, worktrees=self.worktrees
            ).modify(
                state["bug_id"],
                plan.plan_id,
                state["worktree"]["worktree_path"],
                failure_feedback=state.get("repair_feedback", ""),
            )
        return {
            "code_change_report": change.model_dump(mode="json"),
            "current_step": "code_modification",
            "history": [_event(
                "code_modification",
                "completed",
                {"code_change_id": change.code_change_id},
            )],
        }

    def testing(self, state: BugWorkflowState) -> dict[str, Any]:
        change = CodeChangeReport.model_validate(state["code_change_report"])
        try:
            existing_path = self.artifacts.latest_report_path(
                "tests", state["bug_id"]
            )
            existing = TestReport.model_validate(
                self.artifacts.read_json(existing_path)
            )
            worktree = Path(state["worktree"]["worktree_path"])
            current_diff = self.worktrees.git.get_diff(worktree)
            current_hash = hashlib.sha256(
                current_diff.encode("utf-8")
            ).hexdigest()
            report = (
                existing
                if existing.code_change_id == change.code_change_id
                and existing.diff_sha256 == change.diff_sha256
                and current_hash == change.diff_sha256
                else TestingAgent(
                    self.config, self.worktrees
                ).run(
                    state["bug_id"],
                    state["fix_plan"]["plan_id"],
                    state["worktree"]["worktree_path"],
                )
            )
        except ArtifactStoreError:
            report = TestingAgent(
                self.config, self.worktrees
            ).run(
                state["bug_id"],
                state["fix_plan"]["plan_id"],
                state["worktree"]["worktree_path"],
            )
        attempts = state.get("repair_attempts", 0)
        retry = (
            report.overall_status == "failed"
            and attempts < self.config.workflow_max_repair_attempts
        )
        next_status = (
            "awaiting_final_approval"
            if report.overall_status == "passed"
            else "repairing"
            if retry
            else "blocked"
        )
        update: dict[str, Any] = {
            "test_report": report.model_dump(mode="json"),
            "status": next_status,
            "current_step": "testing",
            "history": [_event(
                "testing",
                "repair_scheduled" if retry else report.overall_status,
                {"repair_attempt": attempts + 1} if retry else {},
            )],
        }
        if retry:
            diagnostics = {
                "overall_status": report.overall_status,
                "failed_tests": report.failed_tests[:100],
                "executions": [
                    {
                        "category": item.category,
                        "status": item.status,
                        "reason": item.reason,
                        "output_excerpt": item.output_excerpt[:1500],
                    }
                    for item in report.executions
                    if item.status != "passed"
                ][:10],
            }
            update["repair_attempts"] = attempts + 1
            update["repair_feedback"] = json.dumps(
                diagnostics, ensure_ascii=False
            )[:10000]
        return update

    def repair_prepare(self, state: BugWorkflowState) -> dict[str, Any]:
        report = CodeChangeReport.model_validate(
            state.get("code_change_report") or {}
        )
        worktree_data = state.get("worktree") or {}
        worktree_path = worktree_data.get("worktree_path")
        if not worktree_path:
            raise WorkflowConflictError(
                "Repair retry requires a managed worktree"
            )
        worktree = Path(worktree_path).resolve()
        expected = {item.file_path for item in report.changed_files}
        actual = self.worktrees.git.get_changed_paths(worktree)
        status_lines = self.worktrees.git.get_worktree_status(worktree).splitlines()
        if actual != expected or any(line[:2] != " M" for line in status_lines):
            raise WorkflowConflictError(
                "Repair retry stopped because the managed worktree contains "
                "changes outside the previous generated diff"
            )
        for item in report.changed_files:
            file_path = (worktree / item.file_path).resolve()
            if not file_path.is_relative_to(worktree):
                raise WorkflowConflictError(
                    "Repair retry stopped because a changed path escapes the worktree"
                )
            if hashlib.sha256(file_path.read_bytes()).hexdigest() != item.after_sha256:
                raise WorkflowConflictError(
                    "Repair retry stopped because a generated file changed after testing"
                )
        self.worktrees.git.restore_paths(worktree, sorted(expected))
        if self.worktrees.git.get_worktree_status(worktree):
            raise WorkflowConflictError(
                "Repair retry could not restore the generated diff to a clean worktree"
            )
        return {
            "current_step": "repair_prepare",
            "history": [_event(
                "repair_prepare",
                "completed",
                {
                    "attempt": state.get("repair_attempts", 0),
                    "restored_files": sorted(expected),
                },
            )],
        }

    def final_review_pending(self, state: BugWorkflowState) -> dict[str, Any]:
        return {
            "paused_for": "final_approval",
            "status": "awaiting_final_approval",
            "current_step": "final_approval",
            "history": [_event("final_approval", "paused")],
        }

    def final_approval(self, state: BugWorkflowState) -> dict[str, Any]:
        resumed = interrupt({
            "kind": "final_approval",
            "workflow_id": state["workflow_id"],
            "bug_id": state["bug_id"],
            "plan_id": state["fix_plan"]["plan_id"],
            "plan_version": state["fix_plan"]["plan_version"],
            "diff_sha256": state["code_change_report"]["diff_sha256"],
            "test_run_id": state["test_report"]["test_run_id"],
        })
        approval = self._record_approval(
            state,
            resumed,
            stage="final",
        )
        return {
            "final_approval": approval.model_dump(mode="json"),
            "status": (
                "final_approved"
                if approval.decision == "approved"
                else "rejected"
                if approval.decision == "rejected"
                else "needs_review"
            ),
            "paused_for": None,
            "current_step": "final_approval",
            "history": [_event(
                "final_approval", approval.decision
            )],
        }

    def _record_approval(
        self,
        state: BugWorkflowState,
        resumed: dict[str, Any],
        *,
        stage: Literal["plan", "final"],
    ) -> ApprovalRecord:
        reviewer = self.config.workflow_reviewer_id.strip()
        if not reviewer:
            raise WorkflowConfigurationError(
                "WORKFLOW_REVIEWER_ID is required to record human approval"
            )
        decision = resumed.get("decision")
        if decision not in {"approved", "rejected", "changes_requested"}:
            raise WorkflowResumeError("A valid approval decision is required")
        request = ApprovalDecisionRequest(
            bug_id=state["bug_id"],
            plan_id=state["fix_plan"]["plan_id"],
            plan_version=state["fix_plan"]["plan_version"],
            stage=stage,
            decision=decision,
            reviewer=reviewer,
            comments=resumed.get("comments", ""),
            diff_sha256=(
                state["code_change_report"]["diff_sha256"]
                if stage == "final"
                else None
            ),
        )
        agent = ApprovalAgent(self.config, self.worktrees)
        try:
            return agent.record_decision(request)
        except ApprovalError as exc:
            previous = (
                agent.latest_final_approval(state["bug_id"])
                if stage == "final"
                else agent.get_plan_approval(FixPlan.model_validate(state["fix_plan"]))
            )
            if (
                previous is not None
                and previous.valid
                and previous.decision == decision
                and previous.reviewer == reviewer
                and previous.diff_sha256 == request.diff_sha256
            ):
                return previous
            raise exc

    def pull_request(self, state: BugWorkflowState) -> dict[str, Any]:
        repository = state.get("github_repository")
        base_branch = state.get("github_base_branch")
        if not repository or not base_branch:
            raise WorkflowConfigurationError(
                "GitHub repository and base branch are required for publication"
            )
        from app.schemas.github import CreatePullRequestRequest

        report = PullRequestService(
            self.config,
            backlog=(
                BacklogIntegrationService(self.config)
                if state.get("backlog_issue_id_or_key")
                else None
            ),
        ).create_pull_request(
            CreatePullRequestRequest(
                bug_id=state["bug_id"],
                plan_id=state["fix_plan"]["plan_id"],
                worktree_path=state["worktree"]["worktree_path"],
                repository=repository,
                base_branch=base_branch,
                backlog_issue_id_or_key=state.get(
                    "backlog_issue_id_or_key"
                ),
                workflow_id=state["workflow_id"],
            )
        )
        return {
            "pull_request": report.model_dump(mode="json"),
            "status": "pr_created",
            "current_step": "pull_request",
            "history": [_event(
                "pull_request",
                "created",
                {"pull_request_number": report.number},
            )],
        }

    def local_complete(self, state: BugWorkflowState) -> dict[str, Any]:
        return {
            "status": "completed_local",
            "paused_for": None,
            "current_step": "local_complete",
            "history": [_event(
                "local_complete",
                "completed",
                {
                    "worktree_path": state.get("worktree", {}).get(
                        "worktree_path"
                    ),
                    "test_run_id": state.get("test_report", {}).get(
                        "test_run_id"
                    ),
                },
            )],
        }

    def ci_monitor(self, state: BugWorkflowState) -> dict[str, Any]:
        status = PullRequestService(self.config).refresh_ci(
            state["bug_id"], state["fix_plan"]["plan_id"]
        )
        workflow_status = {
            "success": "completed",
            "failure": "ci_failed",
            "pending": "ci_pending",
            "error": "ci_error",
            "unknown": "ci_unknown",
        }[status.state]
        return {
            "ci_status": status.model_dump(mode="json"),
            "status": workflow_status,
            "paused_for": "ci_pending" if status.state == "pending" else None,
            "current_step": "ci_monitor",
            "history": [_event("ci_monitor", status.state)],
        }


def build_bug_workflow_graph(nodes: WorkflowNodes, checkpointer: Any):
    builder = StateGraph(BugWorkflowState)
    builder.add_node(
        "backlog",
        nodes.backlog,
        retry_policy=RetryPolicy(
            max_attempts=3,
            retry_on=(BacklogAPIError,),
        ),
    )
    builder.add_node(
        "analysis",
        nodes.analysis,
        retry_policy=RetryPolicy(
            max_attempts=2,
            retry_on=(ProviderError,),
        ),
    )
    builder.add_node(
        "code_intelligence",
        nodes.code_intelligence,
        retry_policy=RetryPolicy(
            max_attempts=2,
            retry_on=(ProviderError,),
        ),
    )
    builder.add_node("worktree", nodes.worktree)
    builder.add_node("fix_planning", nodes.fix_planning)
    builder.add_node(
        "plan_blocked",
        lambda state: {
            "status": "blocked",
            "current_step": "fix_planning",
            "history": [_event("fix_planning", "blocked")],
        },
    )
    builder.add_node("business_rule_pending", nodes.business_rule_pending)
    builder.add_node("business_rule", nodes.business_rule)
    builder.add_node("plan_review_pending", nodes.plan_review_pending)
    builder.add_node("plan_approval", nodes.plan_approval)
    builder.add_node("code_modification", nodes.code_modification)
    builder.add_node("testing", nodes.testing)
    builder.add_node("repair_prepare", nodes.repair_prepare)
    builder.add_node("final_review_pending", nodes.final_review_pending)
    builder.add_node("final_approval", nodes.final_approval)
    builder.add_node("local_complete", nodes.local_complete)
    builder.add_node(
        "pull_request",
        nodes.pull_request,
        retry_policy=RetryPolicy(
            max_attempts=2,
            retry_on=(GitHubAPIError,),
        ),
    )
    builder.add_node("ci_monitor", nodes.ci_monitor)

    def ci_wait(state: BugWorkflowState) -> dict[str, Any]:
        interrupt({
            "kind": "ci_pending",
            "workflow_id": state["workflow_id"],
            "bug_id": state["bug_id"],
        })
        return {}

    builder.add_node("ci_wait", ci_wait)

    builder.add_conditional_edges(
        START,
        lambda state: (
            "backlog"
            if state.get("backlog_issue_id_or_key")
            else "analysis"
        ),
        {"backlog": "backlog", "analysis": "analysis"},
    )
    builder.add_edge("backlog", "analysis")
    builder.add_edge("analysis", "code_intelligence")
    builder.add_edge("code_intelligence", "worktree")
    builder.add_edge("worktree", "fix_planning")
    builder.add_conditional_edges(
        "fix_planning",
        lambda state: (
            "business_rule_pending"
            if state["fix_plan"]["status"] == "needs_input"
            else "plan_review_pending"
            if state["fix_plan"]["status"] == "awaiting_human_review"
            else "plan_blocked"
        ),
        {
            "business_rule_pending": "business_rule_pending",
            "plan_review_pending": "plan_review_pending",
            "plan_blocked": "plan_blocked",
        },
    )
    builder.add_edge("plan_blocked", END)
    builder.add_edge("business_rule_pending", "business_rule")
    builder.add_conditional_edges(
        "business_rule",
        lambda state: (
            "plan_review_pending"
            if state["fix_plan"]["status"] == "awaiting_human_review"
            else "plan_blocked"
        ),
        {
            "plan_review_pending": "plan_review_pending",
            "plan_blocked": "plan_blocked",
        },
    )
    builder.add_edge("plan_review_pending", "plan_approval")
    builder.add_conditional_edges(
        "plan_approval",
        lambda state: (
            "code_modification"
            if state.get("status") == "plan_approved"
            else "end"
        ),
        {"code_modification": "code_modification", "end": END},
    )
    builder.add_edge("code_modification", "testing")
    builder.add_conditional_edges(
        "testing",
        lambda state: (
            "repair_prepare"
            if state.get("status") == "repairing"
            else "final_review_pending"
            if state.get("status") == "awaiting_final_approval"
            else "end"
        ),
        {
            "repair_prepare": "repair_prepare",
            "final_review_pending": "final_review_pending",
            "end": END,
        },
    )
    builder.add_edge("repair_prepare", "code_modification")
    builder.add_edge("final_review_pending", "final_approval")
    builder.add_conditional_edges(
        "final_approval",
        lambda state: (
            "end"
            if state.get("status") != "final_approved"
            else "pull_request"
            if state.get("github_repository")
            else "local_complete"
        ),
        {
            "pull_request": "pull_request",
            "local_complete": "local_complete",
            "end": END,
        },
    )
    builder.add_edge("local_complete", END)
    builder.add_edge("pull_request", "ci_monitor")
    builder.add_conditional_edges(
        "ci_monitor",
        lambda state: "wait" if state.get("status") == "ci_pending" else "end",
        {"wait": "ci_wait", "end": END},
    )
    builder.add_edge("ci_wait", "ci_monitor")
    return builder.compile(checkpointer=checkpointer)


class BugWorkflowService:
    def __init__(self, config: Settings):
        self.config = config

    def healthcheck(self) -> dict[str, str]:
        with self._checkpointer():
            pass
        if self.config.workflow_checkpointer == "postgres":
            from app.workflows.job_queue import WorkflowJobQueue

            WorkflowJobQueue(self.config).healthcheck()
        return {
            "status": "ready",
            "workflow_storage": self.config.workflow_checkpointer,
        }

    @contextmanager
    def _checkpointer(self) -> Iterator[Any]:
        if self.config.workflow_checkpointer == "postgres":
            database_url = self.config.workflow_database_url.get_secret_value()
            if not database_url:
                raise WorkflowConfigurationError(
                    "WORKFLOW_DATABASE_URL is required for PostgreSQL checkpoints"
                )
            stack = ExitStack()
            try:
                try:
                    saver = stack.enter_context(
                        PostgresSaver.from_conn_string(database_url)
                    )
                    saver.setup()
                except (psycopg.Error, ValueError, OSError) as exc:
                    logger.error(
                        "Could not initialize PostgreSQL workflow storage"
                    )
                    raise WorkflowConfigurationError(
                        "PostgreSQL workflow storage is unavailable"
                    ) from exc
                yield saver
            finally:
                stack.close()
            return

        if self.config.app_env.casefold() in {"production", "prod"}:
            raise WorkflowConfigurationError(
                "Production workflows require the PostgreSQL checkpointer"
            )
        path = self.config.workflow_sqlite_path.expanduser().absolute()
        stack = ExitStack()
        try:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                saver = stack.enter_context(
                    SqliteSaver.from_conn_string(str(path))
                )
                saver.setup()
            except (sqlite3.Error, OSError, ValueError) as exc:
                logger.error("Could not initialize SQLite workflow storage")
                raise WorkflowConfigurationError(
                    "SQLite workflow storage is unavailable"
                ) from exc
            yield saver
        finally:
            stack.close()

    @staticmethod
    def _config(workflow_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": workflow_id}}

    @staticmethod
    def _request_hash(request: BugWorkflowStartRequest) -> str:
        payload = request.model_dump(mode="json", exclude={"workflow_id"})
        return hashlib.sha256(
            json.dumps(
                payload, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _snapshot(
        workflow_id: str, values: dict[str, Any]
    ) -> BugWorkflowSnapshot:
        outputs = {
            key: values[key]
            for key in (
                "source_issue",
                "root_cause_report",
                "worktree",
                "fix_plan",
                "plan_approval",
                "code_change_report",
                "test_report",
                "final_approval",
                "pull_request",
                "ci_status",
                "collaboration_messages",
                "repair_attempts",
            )
            if key in values
        }
        history = [
            WorkflowHistoryEvent.model_validate(item)
            for item in values.get("history", [])
        ]
        return BugWorkflowSnapshot(
            workflow_id=workflow_id,
            bug_id=values.get("bug_id", ""),
            status=values.get("status", "running"),
            current_step=values.get("current_step"),
            paused_for=values.get("paused_for"),
            error=values.get("error"),
            history=history,
            outputs=outputs,
        )

    @staticmethod
    def _save_failure(graph, config: dict[str, Any], exc: Exception) -> None:
        try:
            snapshot = graph.get_state(config)
            values = snapshot.values or {}
            graph.update_state(
                config,
                {
                    "status": "failed",
                    "error": type(exc).__name__,
                    "history": [_event(
                        values.get("current_step", "workflow"),
                        "failed",
                        {"error_type": type(exc).__name__},
                    )],
                },
            )
        except Exception:
            logger.exception("Could not persist workflow failure state")

    def start(
        self, request: BugWorkflowStartRequest
    ) -> BugWorkflowSnapshot:
        config = self._config(request.workflow_id)
        request_hash = self._request_hash(request)
        initial = cast(BugWorkflowState, {
            **request.model_dump(mode="json"),
            "request_hash": request_hash,
            "status": "running",
            "current_step": "queued",
            "paused_for": None,
            "history": [],
            "repair_attempts": 0,
            "repair_feedback": "",
        })
        with self._checkpointer() as saver:
            graph = build_bug_workflow_graph(
                WorkflowNodes(self.config), saver
            )
            current = graph.get_state(config)
            if current.values:
                if current.values.get("request_hash") != request_hash:
                    raise WorkflowConflictError(
                        "Workflow ID already belongs to different inputs"
                    )
                return self._snapshot(
                    request.workflow_id, current.values
                )
            try:
                result = graph.invoke(initial, config=config)
            except Exception as exc:
                self._save_failure(graph, config, exc)
                raise
        return self._snapshot(request.workflow_id, result)

    def resume(
        self,
        workflow_id: str,
        request: BugWorkflowResumeRequest,
    ) -> BugWorkflowSnapshot:
        with self._checkpointer() as saver:
            graph = build_bug_workflow_graph(
                WorkflowNodes(self.config), saver
            )
            config = self._config(workflow_id)
            current = graph.get_state(config)
            if not current.values:
                raise WorkflowNotFoundError("Workflow checkpoint was not found")
            pending = current.values.get("paused_for")
            self.validate_resume(pending, request)
            payload = request.model_dump(exclude_none=True)
            try:
                result = graph.invoke(
                    Command(resume=payload), config=config
                )
            except Exception as exc:
                self._save_failure(graph, config, exc)
                raise
        return self._snapshot(workflow_id, result)

    @staticmethod
    def validate_resume(
        pending: str | None,
        request: BugWorkflowResumeRequest,
    ) -> None:
        if pending == "business_rule":
            if not request.rule or request.decision is not None:
                raise WorkflowResumeError(
                    "A business-rule response is required for this pause"
                )
        elif pending == "ci_pending":
            if (
                request.rule is not None
                or request.decision is not None
                or request.test_only
                or request.comments
            ):
                raise WorkflowResumeError(
                    "CI refresh does not accept a human decision"
                )
        elif pending in {"plan_approval", "final_approval"}:
            if request.decision is None or request.rule is not None:
                raise WorkflowResumeError(
                    "An approval decision is required for this pause"
                )
        else:
            raise WorkflowResumeError(
                "Workflow is not waiting for a human response"
            )

    def collaboration_log(self, workflow_id: str) -> CollaborationLog:
        snapshot = self.get(workflow_id)
        messages = [
            CollaborationMessage.model_validate(item)
            for item in snapshot.outputs.get("collaboration_messages", [])
        ]
        manual_repair_attempts = sum(
            item.message_type == "repair-attempt" for item in messages
        )
        automatic_repair_attempts = int(
            snapshot.outputs.get("repair_attempts", 0)
        )
        return CollaborationLog(
            workflow_id=workflow_id,
            max_rounds=self.config.workflow_max_debate_rounds,
            max_repair_attempts=self.config.workflow_max_repair_attempts,
            current_round=max((item.round_number for item in messages), default=0),
            retry_count=max(
                manual_repair_attempts, automatic_repair_attempts
            ),
            messages=messages,
        )

    def record_collaboration_message(
        self,
        workflow_id: str,
        message: CollaborationMessage,
    ) -> CollaborationLog:
        if message.round_number > self.config.workflow_max_debate_rounds:
            raise WorkflowResumeError(
                "Collaboration message exceeds the configured debate-round limit"
            )
        with self._checkpointer() as saver:
            graph = build_bug_workflow_graph(
                WorkflowNodes(self.config), saver
            )
            config = self._config(workflow_id)
            current = graph.get_state(config)
            if not current.values:
                raise WorkflowNotFoundError("Workflow checkpoint was not found")
            messages = current.values.get("collaboration_messages", [])
            message_ids = {item.get("message_id") for item in messages}
            if message.message_id in message_ids:
                raise WorkflowConflictError(
                    "Collaboration message ID already exists"
                )
            if message.response_to and message.response_to not in message_ids:
                raise WorkflowResumeError(
                    "Collaboration response_to must reference a stored message"
                )
            manual_repair_attempts = sum(
                item.get("message_type") == "repair-attempt"
                for item in messages
            )
            repair_attempts = max(
                manual_repair_attempts,
                int(current.values.get("repair_attempts", 0)),
            )
            if (
                message.message_type == "repair-attempt"
                and repair_attempts >= self.config.workflow_max_repair_attempts
            ):
                raise WorkflowResumeError(
                    "Collaboration repair-attempt limit has been reached"
                )
            graph.update_state(
                config,
                {
                    "collaboration_messages": [
                        message.model_dump(mode="json")
                    ]
                },
            )
        return self.collaboration_log(workflow_id)

    def get(self, workflow_id: str) -> BugWorkflowSnapshot:
        values: dict[str, Any] | None = None
        with self._checkpointer() as saver:
            graph = build_bug_workflow_graph(
                WorkflowNodes(self.config), saver
            )
            current = graph.get_state(self._config(workflow_id))
            values = current.values or None

        job_status = None
        if self.config.workflow_checkpointer == "postgres":
            from app.workflows.job_queue import WorkflowJobQueue

            job_status = WorkflowJobQueue(self.config).latest_status(
                workflow_id
            )
        if values is None:
            if job_status is None:
                raise WorkflowNotFoundError(
                    "Workflow checkpoint was not found"
                )
            return BugWorkflowSnapshot(
                workflow_id=workflow_id,
                bug_id="",
                status=(
                    "queued"
                    if job_status["status"] == "queued"
                    else "running"
                    if job_status["status"] == "running"
                    else "failed"
                ),
                current_step=job_status["action"],
                error=job_status["error"],
            )

        snapshot = self._snapshot(workflow_id, values)
        if job_status and job_status["status"] in {"queued", "running"}:
            snapshot.status = (
                "queued"
                if job_status["status"] == "queued"
                else "worker_running"
            )
            snapshot.current_step = job_status["action"]
        elif job_status and job_status["status"] == "failed":
            snapshot.status = "failed"
            snapshot.error = job_status["error"]
        return snapshot
