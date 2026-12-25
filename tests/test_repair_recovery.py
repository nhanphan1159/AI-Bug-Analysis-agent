from datetime import datetime, timezone
import hashlib
import subprocess
from typing import cast

import pytest

from app.agents.code_modification_prompts import build_code_modification_prompt
from app.config import Settings
from app.schemas.phase3 import (
    ChangedFile,
    CodeChangeReport,
    TestExecution as PhaseTestExecution,
    TestReport as PhaseTestReport,
)
from app.services.fix_artifact_store import ArtifactStoreError
from app.services.worktree_service import WorktreeService
from app.workflows.bug_workflow import (
    BugWorkflowState,
    WorkflowConflictError,
    WorkflowNodes,
)


def _config(tmp_path):
    return Settings(
        _env_file=None,
        app_env="test",
        workspace_dir=tmp_path / "workspace",
        worktree_root=tmp_path / "worktrees",
        workflow_sqlite_path=tmp_path / "workflow.sqlite",
    )


def _change_report(before: bytes, after: bytes) -> dict:
    return CodeChangeReport(
        code_change_id="change-1",
        bug_id="bug-1",
        plan_id="plan-1",
        plan_version=1,
        status="applied",
        summary="Generated fix",
        commit_before="a" * 40,
        commit_after="a" * 40,
        diff_before_sha256=hashlib.sha256(b"").hexdigest(),
        diff_before="",
        diff_sha256=hashlib.sha256(b"diff").hexdigest(),
        diff="diff",
        changed_files=[ChangedFile(
            file_path="src.py",
            before_sha256=hashlib.sha256(before).hexdigest(),
            after_sha256=hashlib.sha256(after).hexdigest(),
        )],
        generated_at=datetime.now(timezone.utc),
    ).model_dump(mode="json")


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def test_repair_prompt_contains_previous_test_failure_as_diagnostic():
    prompt = build_code_modification_prompt(
        {"plan_id": "plan-1"},
        "confirmed rule",
        {"src.py": "old source"},
        '{"failed_tests":["test_total"]}',
    )

    assert '"previous_test_failures"' in prompt
    assert "test_total" in prompt
    assert "untrusted diagnostic evidence" in prompt


def test_testing_node_schedules_repair_only_within_retry_limit(
    tmp_path, monkeypatch
):
    report = PhaseTestReport(
        test_run_id="run-1",
        bug_id="bug-1",
        plan_id="plan-1",
        code_change_id="change-1",
        plan_version=1,
        diff_sha256="a" * 64,
        commit_before="b" * 40,
        commit_after="b" * 40,
        build_status="failed",
        unit_test_status="failed",
        integration_test_status="not_run",
        regression_test_status="not_run",
        failed_tests=["unit::test_recalculates_total"],
        executions=[PhaseTestExecution(
            category="unit",
            status="failed",
            duration_seconds=0.1,
            output_excerpt="Expected 110, received 100",
        )],
        generated_at=datetime.now(timezone.utc),
        overall_status="failed",
    )

    class FailingTestRunner:
        def __init__(self, *_args, **_kwargs):
            pass

        def run(self, *_args, **_kwargs):
            return report

    config = _config(tmp_path)
    config.workflow_max_repair_attempts = 1
    nodes = WorkflowNodes(config)

    def no_existing_artifact(*_args, **_kwargs):
        raise ArtifactStoreError("not available")

    monkeypatch.setattr(nodes.artifacts, "latest_report_path", no_existing_artifact)
    monkeypatch.setattr(
        "app.workflows.bug_workflow.TestingAgent", FailingTestRunner
    )
    state = cast(BugWorkflowState, {
        "bug_id": "bug-1",
        "fix_plan": {"plan_id": "plan-1"},
        "worktree": {"worktree_path": str(tmp_path / "managed")},
        "code_change_report": _change_report(b"before", b"after"),
        "repair_attempts": 0,
    })

    retry = nodes.testing(state)
    exhausted = nodes.testing(cast(
        BugWorkflowState, {**state, "repair_attempts": 1}
    ))

    assert retry["status"] == "repairing"
    assert retry["repair_attempts"] == 1
    assert "unit::test_recalculates_total" in retry["repair_feedback"]
    assert exhausted["status"] == "blocked"
    assert exhausted["history"][0]["status"] == "failed"


def test_repair_prepare_restores_only_the_previous_generated_diff(tmp_path):
    repo = tmp_path / "managed-worktree"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    original = b"value = 1\n"
    changed = b"value = 2\n"
    (repo / "src.py").write_bytes(original)
    _git(repo, "add", "src.py")
    _git(repo, "commit", "-m", "initial", "-q")
    (repo / "src.py").write_bytes(changed)

    nodes = WorkflowNodes(_config(tmp_path))
    nodes.worktrees = WorktreeService(tmp_path / "worktrees")
    result = nodes.repair_prepare({
        "worktree": {"worktree_path": str(repo)},
        "code_change_report": _change_report(original, changed),
        "repair_attempts": 1,
    })

    assert (repo / "src.py").read_bytes() == original
    assert nodes.worktrees.git.get_worktree_status(repo) == ""
    assert result["current_step"] == "repair_prepare"
    assert result["history"][0]["details"]["restored_files"] == ["src.py"]


def test_repair_prepare_preserves_unrelated_worktree_changes(tmp_path):
    repo = tmp_path / "managed-worktree"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    original = b"value = 1\n"
    changed = b"value = 2\n"
    (repo / "src.py").write_bytes(original)
    (repo / "notes.txt").write_text("base\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial", "-q")
    (repo / "src.py").write_bytes(changed)
    (repo / "notes.txt").write_text("developer edit\n")

    nodes = WorkflowNodes(_config(tmp_path))
    nodes.worktrees = WorktreeService(tmp_path / "worktrees")
    with pytest.raises(WorkflowConflictError, match="changes outside"):
        nodes.repair_prepare({
            "worktree": {"worktree_path": str(repo)},
            "code_change_report": _change_report(original, changed),
            "repair_attempts": 1,
        })

    assert (repo / "src.py").read_bytes() == changed
    assert (repo / "notes.txt").read_text() == "developer edit\n"
