"""Regression coverage for workflow publication and CI checkpoints (offline)."""

from types import SimpleNamespace

import pytest

from app.config import Settings
from app.schemas.workflow import BugWorkflowResumeRequest, BugWorkflowStartRequest
from app.workflows import bug_workflow
from test_workflow_orchestration import FakeWorkflowNodes


def _settings(tmp_path):
    return Settings(
        _env_file=None,
        app_env="test",
        workspace_dir=tmp_path / "workspace",
        worktree_root=tmp_path / "worktrees",
        workflow_sqlite_path=tmp_path / "workflow.sqlite",
        workflow_reviewer_id="reviewer",
    )


def test_backlog_pull_request_receives_integration_and_issue_key(tmp_path, monkeypatch):
    captured = {}

    class FakeBacklog:
        def __init__(self, config):
            captured["backlog_config"] = config

    class FakePullRequestService:
        def __init__(self, config, *, backlog=None):
            captured["config"] = config
            captured["backlog"] = backlog

        def create_pull_request(self, request):
            captured["request"] = request
            return SimpleNamespace(number=17, model_dump=lambda **_: {"number": 17})

    monkeypatch.setattr(bug_workflow, "BacklogIntegrationService", FakeBacklog)
    monkeypatch.setattr(bug_workflow, "PullRequestService", FakePullRequestService)
    config = _settings(tmp_path)
    state = {
        "workflow_id": "11111111-1111-4111-8111-111111111111",
        "bug_id": "bug-1",
        "fix_plan": {"plan_id": "22222222-2222-4222-8222-222222222222"},
        "worktree": {"worktree_path": "/managed/worktree"},
        "github_repository": "acme/example",
        "github_base_branch": "main",
        "backlog_issue_id_or_key": "BUG-1",
    }
    result = bug_workflow.WorkflowNodes(config).pull_request(state)

    assert captured["config"] is config
    assert isinstance(captured["backlog"], FakeBacklog)
    assert captured["backlog_config"] is config
    assert captured["request"].backlog_issue_id_or_key == "BUG-1"
    assert result["pull_request"]["number"] == 17
    assert result["status"] == "pr_created"


def test_pending_ci_is_checkpointed_and_refreshed_without_republishing(tmp_path, monkeypatch):
    ci_states = ["pending", "pending", "success"]

    class FakeCIService:
        def __init__(self, config):
            pass

        def refresh_ci(self, bug_id, plan_id):
            assert (bug_id, plan_id) == ("bug-1", "plan-1")
            state = ci_states.pop(0)
            return SimpleNamespace(
                state=state, model_dump=lambda **_: {"state": state}
            )

    class PendingNodes(FakeWorkflowNodes):
        calls = {}
        needs_input = False
        planned_status = None
        test_status = "passed"
        fail_first_analysis = False
        ci_monitor = bug_workflow.WorkflowNodes.ci_monitor

        def __init__(self, config):
            self.config = config

    monkeypatch.setattr(bug_workflow, "PullRequestService", FakeCIService)
    monkeypatch.setattr(bug_workflow, "WorkflowNodes", PendingNodes)
    config = _settings(tmp_path)
    service = bug_workflow.BugWorkflowService(config)
    workflow_id = "11111111-1111-4111-8111-111111111111"
    request = BugWorkflowStartRequest(
        workflow_id=workflow_id,
        bug_id="bug-1",
        repo_path="/repo",
        video_path="/recording.mp4",
        title="Issue",
        description="Description",
        github_repository="acme/example",
        github_base_branch="main",
    )
    assert service.start(request).paused_for == "plan_approval"
    assert service.resume(
        workflow_id, BugWorkflowResumeRequest(decision="approved")
    ).paused_for == "final_approval"
    pending = service.resume(
        workflow_id, BugWorkflowResumeRequest(decision="approved")
    )
    assert pending.status == "ci_pending"
    assert pending.paused_for == "ci_pending"
    assert service.get(workflow_id).outputs["ci_status"]["state"] == "pending"
    assert PendingNodes.calls["pull_request"] == 1
    with pytest.raises(bug_workflow.WorkflowResumeError):
        service.resume(workflow_id, BugWorkflowResumeRequest(decision="approved"))
    assert len(ci_states) == 2

    still_pending = bug_workflow.BugWorkflowService(config).resume(
        workflow_id, BugWorkflowResumeRequest()
    )
    assert still_pending.status == "ci_pending"
    assert still_pending.paused_for == "ci_pending"
    assert len(ci_states) == 1

    completed = bug_workflow.BugWorkflowService(config).resume(
        workflow_id, BugWorkflowResumeRequest()
    )
    assert completed.status == "completed"
    assert completed.paused_for is None
    assert completed.outputs["ci_status"]["state"] == "success"
    assert bug_workflow.BugWorkflowService(config).get(workflow_id).status == "completed"
    assert PendingNodes.calls["pull_request"] == 1
    assert ci_states == []
    assert [event.step for event in completed.history].count("ci_monitor") == 3
    assert [event.step for event in completed.history].count("pull_request") == 1
