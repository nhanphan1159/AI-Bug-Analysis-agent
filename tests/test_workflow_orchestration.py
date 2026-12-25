import pytest
from fastapi import HTTPException
from langgraph.types import interrupt
from pydantic import SecretStr

from app.api import auth
from app.api.auth import require_workflow_operator
from app.config import Settings
from app.errors import ProviderError
from app.schemas.workflow import (
    BugWorkflowResumeRequest,
    BugWorkflowStartRequest,
)
from app.workflows.bug_workflow import (
    BugWorkflowService,
    WorkflowConflictError,
    WorkflowResumeError,
)


WORKFLOW_ID = "11111111-1111-4111-8111-111111111111"


class FakeWorkflowNodes:
    calls = {}
    needs_input = True
    test_status = "passed"
    planned_status = None
    fail_first_analysis = False
    repair_first_test = False

    def __init__(self, _config):
        pass

    @classmethod
    def record(cls, name):
        cls.calls[name] = cls.calls.get(name, 0) + 1

    def update(self, name, event_status="completed", **values):
        return {
            **values,
            "current_step": name,
            "history": [{
                "step": name,
                "status": event_status,
                "occurred_at": "2025-01-01T00:00:00+00:00",
                "details": {},
            }],
        }

    def backlog(self, state):
        self.record("backlog")
        return self.update(
            "backlog",
            title="Issue title",
            description="Issue description",
            source_issue={"issue_key": "DEMO-1"},
        )

    def analysis(self, state):
        self.record("analysis")
        if self.fail_first_analysis and self.calls["analysis"] == 1:
            raise ProviderError("transient model error")
        return self.update(
            "analysis", root_cause_report={"bug_id": state["bug_id"]}
        )

    def code_intelligence(self, state):
        self.record("code_intelligence")
        return self.update(
            "code_intelligence",
            root_cause_report={"bug_id": state["bug_id"], "v2": True},
        )

    def worktree(self, _state):
        self.record("worktree")
        return self.update(
            "worktree", worktree={"worktree_path": "/managed/worktree"}
        )

    def fix_planning(self, _state):
        self.record("fix_planning")
        return self.update(
            "fix_planning",
            status="awaiting_business_rule",
            fix_plan={
                "plan_id": "plan-1",
                "plan_version": 1,
                "status": (
                    "needs_input"
                    if self.needs_input
                    else self.planned_status or "awaiting_human_review"
                ),
                "business_rule_validation": {
                    "clarification_question": "What rule should apply?"
                },
            }
        )

    def business_rule_pending(self, _state):
        return self.update(
            "business_rule_pending",
            "paused",
            paused_for="business_rule",
            status="awaiting_business_rule",
        )

    def business_rule(self, state):
        decision = interrupt(
            {"kind": "business_rule", "workflow_id": state["workflow_id"]}
        )
        self.record("business_rule")
        return self.update(
            "business_rule",
            status="awaiting_human_review",
            paused_for=None,
            rule=decision["rule"],
            fix_plan={
                **state["fix_plan"],
                "status": "awaiting_human_review",
                "business_rule_validation": {"status": "verified"},
            },
        )

    def plan_review_pending(self, _state):
        return self.update(
            "plan_review_pending",
            "paused",
            paused_for="plan_approval",
            status="awaiting_plan_approval",
        )

    def plan_approval(self, state):
        request = interrupt({"kind": "plan_approval"})
        self.record("plan_approval")
        return self.update(
            "plan_approval",
            status=(
                "plan_approved"
                if request["decision"] == "approved"
                else "rejected"
            ),
            paused_for=None,
            plan_approval={"decision": request["decision"]},
        )

    def code_modification(self, _state):
        self.record("code_modification")
        return self.update(
            "code_modification",
            code_change_report={"code_change_id": "change-1"},
        )

    def testing(self, _state):
        self.record("testing")
        attempt = self.calls["testing"]
        if self.repair_first_test and attempt == 1:
            return self.update(
                "testing",
                status="repairing",
                repair_attempts=1,
                repair_feedback='{"failed_tests":["unit:test"]}',
                test_report={"overall_status": "failed"},
            )
        status = "passed" if self.repair_first_test else self.test_status
        return self.update(
            "testing",
            status=(
                "awaiting_final_approval"
                if status == "passed"
                else "blocked"
            ),
            test_report={"overall_status": status},
        )

    def repair_prepare(self, _state):
        self.record("repair_prepare")
        return self.update("repair_prepare")

    def final_review_pending(self, _state):
        return self.update(
            "final_review_pending",
            "paused",
            paused_for="final_approval",
            status="awaiting_final_approval",
        )

    def final_approval(self, _state):
        request = interrupt({"kind": "final_approval"})
        self.record("final_approval")
        return self.update(
            "final_approval",
            status=(
                "final_approved"
                if request["decision"] == "approved"
                else "rejected"
            ),
            paused_for=None,
            final_approval={"decision": request["decision"]},
        )

    def local_complete(self, _state):
        self.record("local_complete")
        return self.update("local_complete", status="completed_local")

    def pull_request(self, _state):
        self.record("pull_request")
        return self.update(
            "pull_request",
            status="pr_created",
            pull_request={"number": 7},
        )

    def ci_monitor(self, _state):
        self.record("ci_monitor")
        return self.update(
            "ci_monitor",
            status="ci_failed",
            ci_status={"state": "failure"},
        )


def _config(tmp_path):
    FakeWorkflowNodes.calls = {}
    FakeWorkflowNodes.repair_first_test = False
    return Settings(
        _env_file=None,
        app_env="test",
        workspace_dir=tmp_path / "workspace",
        worktree_root=tmp_path / "worktrees",
        workflow_sqlite_path=tmp_path / "workflow.sqlite",
        workflow_reviewer_id="test-reviewer",
    )


def _start_request(*, backlog=True):
    return BugWorkflowStartRequest(
        workflow_id=WORKFLOW_ID,
        bug_id="workflow-test",
        repo_path="/repo",
        video_path="/recording.mp4",
        title=None if backlog else "Issue title",
        description=None if backlog else "Issue description",
        backlog_issue_id_or_key="DEMO-1" if backlog else None,
        github_repository="acme/example",
        github_base_branch="main",
    )


def test_workflow_resumes_from_sqlite_after_business_rule_and_approvals(
    tmp_path, monkeypatch
):
    FakeWorkflowNodes.fail_first_analysis = True
    FakeWorkflowNodes.needs_input = True
    FakeWorkflowNodes.test_status = "passed"
    monkeypatch.setattr(
        "app.workflows.bug_workflow.WorkflowNodes", FakeWorkflowNodes
    )
    config = _config(tmp_path)
    request = _start_request(backlog=True)

    first = BugWorkflowService(config).start(request)
    duplicate = BugWorkflowService(config).start(request)
    assert first.paused_for == "business_rule"
    assert duplicate.status == first.status
    assert FakeWorkflowNodes.calls["backlog"] == 1
    assert FakeWorkflowNodes.calls["analysis"] == 2
    assert FakeWorkflowNodes.calls["code_intelligence"] == 1

    after_rule = BugWorkflowService(config).resume(
        WORKFLOW_ID,
        BugWorkflowResumeRequest(rule="Use 10 percent.", test_only=False),
    )
    assert after_rule.paused_for == "plan_approval"
    after_plan = BugWorkflowService(config).resume(
        WORKFLOW_ID,
        BugWorkflowResumeRequest(decision="approved"),
    )
    assert after_plan.paused_for == "final_approval"
    after_final = BugWorkflowService(config).resume(
        WORKFLOW_ID,
        BugWorkflowResumeRequest(decision="approved"),
    )
    recovered = BugWorkflowService(config).get(WORKFLOW_ID)

    assert after_final.status == "ci_failed"
    assert recovered.status == "ci_failed"
    assert recovered.outputs["pull_request"]["number"] == 7
    assert [event.step for event in recovered.history].count("pull_request") == 1
    assert FakeWorkflowNodes.calls["pull_request"] == 1
    assert FakeWorkflowNodes.calls["ci_monitor"] == 1


def test_local_only_workflow_completes_without_github_publication(
    tmp_path, monkeypatch
):
    FakeWorkflowNodes.fail_first_analysis = False
    FakeWorkflowNodes.needs_input = False
    FakeWorkflowNodes.test_status = "passed"
    monkeypatch.setattr(
        "app.workflows.bug_workflow.WorkflowNodes", FakeWorkflowNodes
    )
    config = _config(tmp_path)
    workflow_id = "55555555-5555-4555-8555-555555555555"
    request = BugWorkflowStartRequest(
        workflow_id=workflow_id,
        bug_id="workflow-local-only",
        repo_path="/repo",
        video_path="/recording.mp4",
        title="Local-only workflow test",
        description="No remote publication should occur.",
    )

    paused = BugWorkflowService(config).start(request)
    after_plan = BugWorkflowService(config).resume(
        workflow_id,
        BugWorkflowResumeRequest(decision="approved"),
    )
    completed = BugWorkflowService(config).resume(
        workflow_id,
        BugWorkflowResumeRequest(decision="approved"),
    )

    assert paused.paused_for == "plan_approval"
    assert after_plan.paused_for == "final_approval"
    assert completed.status == "completed_local"
    assert completed.current_step == "local_complete"
    assert FakeWorkflowNodes.calls.get("pull_request", 0) == 0
    assert FakeWorkflowNodes.calls.get("ci_monitor", 0) == 0


def test_failed_tests_trigger_bounded_repair_and_retest(tmp_path, monkeypatch):
    FakeWorkflowNodes.fail_first_analysis = False
    FakeWorkflowNodes.needs_input = False
    FakeWorkflowNodes.test_status = "failed"
    monkeypatch.setattr(
        "app.workflows.bug_workflow.WorkflowNodes", FakeWorkflowNodes
    )
    config = _config(tmp_path)
    FakeWorkflowNodes.repair_first_test = True
    config.workflow_max_repair_attempts = 1
    workflow = BugWorkflowService(config)
    paused = workflow.start(_start_request(backlog=False))
    assert paused.paused_for == "plan_approval"

    recovered = workflow.resume(
        WORKFLOW_ID,
        BugWorkflowResumeRequest(decision="approved"),
    )

    assert recovered.paused_for == "final_approval"
    assert recovered.outputs["repair_attempts"] == 1
    assert FakeWorkflowNodes.calls["code_modification"] == 2
    assert FakeWorkflowNodes.calls["repair_prepare"] == 1
    assert FakeWorkflowNodes.calls["testing"] == 2


def test_rejected_plan_and_failed_tests_cannot_reach_publication(
    tmp_path, monkeypatch
):
    FakeWorkflowNodes.fail_first_analysis = False
    FakeWorkflowNodes.needs_input = False
    FakeWorkflowNodes.test_status = "passed"
    monkeypatch.setattr(
        "app.workflows.bug_workflow.WorkflowNodes", FakeWorkflowNodes
    )
    config = _config(tmp_path)
    request = _start_request(backlog=False)
    paused = BugWorkflowService(config).start(request)
    assert paused.paused_for == "plan_approval"
    rejected = BugWorkflowService(config).resume(
        WORKFLOW_ID,
        BugWorkflowResumeRequest(decision="rejected"),
    )
    assert rejected.status == "rejected"
    assert FakeWorkflowNodes.calls.get("code_modification", 0) == 0
    assert FakeWorkflowNodes.calls.get("pull_request", 0) == 0

    FakeWorkflowNodes.calls = {}
    FakeWorkflowNodes.test_status = "failed"
    failed_workflow_id = "22222222-2222-4222-8222-222222222222"
    request = _start_request(backlog=False).model_copy(
        update={"workflow_id": failed_workflow_id}
    )
    paused = BugWorkflowService(config).start(request)
    tested = BugWorkflowService(config).resume(
        failed_workflow_id,
        BugWorkflowResumeRequest(decision="approved"),
    )
    assert tested.status == "blocked"
    assert FakeWorkflowNodes.calls.get("final_approval", 0) == 0
    assert FakeWorkflowNodes.calls.get("pull_request", 0) == 0


def test_unreviewable_plan_and_rejected_final_approval_stop_publication(
    tmp_path, monkeypatch
):
    FakeWorkflowNodes.fail_first_analysis = False
    FakeWorkflowNodes.needs_input = False
    FakeWorkflowNodes.test_status = "passed"
    FakeWorkflowNodes.planned_status = "needs_review"
    monkeypatch.setattr(
        "app.workflows.bug_workflow.WorkflowNodes", FakeWorkflowNodes
    )
    config = _config(tmp_path)
    blocked_id = "33333333-3333-4333-8333-333333333333"
    blocked = BugWorkflowService(config).start(
        _start_request(backlog=False).model_copy(
            update={"workflow_id": blocked_id}
        )
    )
    assert blocked.status == "blocked"
    assert FakeWorkflowNodes.calls.get("plan_approval", 0) == 0

    FakeWorkflowNodes.calls = {}
    FakeWorkflowNodes.planned_status = None
    rejected_id = "44444444-4444-4444-8444-444444444444"
    BugWorkflowService(config).start(
        _start_request(backlog=False).model_copy(
            update={"workflow_id": rejected_id}
        )
    )
    approved_plan = BugWorkflowService(config).resume(
        rejected_id,
        BugWorkflowResumeRequest(decision="approved"),
    )
    assert approved_plan.paused_for == "final_approval"
    rejected_final = BugWorkflowService(config).resume(
        rejected_id,
        BugWorkflowResumeRequest(decision="rejected"),
    )
    assert rejected_final.status == "rejected"
    assert FakeWorkflowNodes.calls.get("pull_request", 0) == 0


def test_workflow_id_rejects_different_start_inputs_and_invalid_resume(
    tmp_path, monkeypatch
):
    FakeWorkflowNodes.fail_first_analysis = False
    FakeWorkflowNodes.needs_input = True
    monkeypatch.setattr(
        "app.workflows.bug_workflow.WorkflowNodes", FakeWorkflowNodes
    )
    service = BugWorkflowService(_config(tmp_path))
    service.start(_start_request(backlog=False))
    changed = _start_request(backlog=False).model_copy(
        update={"description": "Different inputs"}
    )
    with pytest.raises(WorkflowConflictError):
        service.start(changed)
    with pytest.raises(WorkflowResumeError, match="business-rule response"):
        service.resume(
            WORKFLOW_ID,
            BugWorkflowResumeRequest(decision="approved"),
        )


def test_workflow_operator_authorization_requires_configured_bearer_token(
    monkeypatch,
):
    monkeypatch.setattr(
        auth.settings,
        "workflow_approval_token",
        SecretStr("operator-token"),
    )
    with pytest.raises(HTTPException) as missing:
        require_workflow_operator(None)
    with pytest.raises(HTTPException) as invalid:
        require_workflow_operator("Bearer wrong-token")

    assert missing.value.status_code == 401
    assert invalid.value.status_code == 401
    assert require_workflow_operator("Bearer operator-token") is None
