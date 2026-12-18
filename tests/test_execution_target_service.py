from pathlib import Path

import pytest

from app.services.execution_target_service import (
    ExecutionTargetError,
    ExecutionTargetService,
)


class FakeGitService:
    def __init__(self, branch="feature/local-fix", status=""):
        self.branch = branch
        self.status = status

    def validate_repository(self, repo_path):
        return Path(repo_path)

    def get_current_branch(self, repo_path):
        return self.branch

    def get_current_commit(self, repo_path):
        return "a" * 40

    def get_worktree_status(self, repo_path):
        return self.status


def test_inspect_direct_branch_returns_current_branch_without_mutation(tmp_path):
    service = ExecutionTargetService(FakeGitService())

    target = service.inspect_direct_branch("bug-123", tmp_path)

    assert target.mode == "direct_branch"
    assert target.repository == str(tmp_path)
    assert target.branch_name == "feature/local-fix"
    assert target.base_commit == "a" * 40
    assert target.working_tree_clean is True
    assert target.status == "ready"


def test_inspect_direct_branch_rejects_dirty_repository(tmp_path):
    service = ExecutionTargetService(FakeGitService(status=" M src/App.jsx\n"))

    with pytest.raises(ExecutionTargetError, match="clean working tree"):
        service.inspect_direct_branch("bug-123", tmp_path)


def test_inspect_direct_branch_rejects_detached_head(tmp_path):
    service = ExecutionTargetService(FakeGitService(branch=None))

    with pytest.raises(ExecutionTargetError, match="detached HEAD"):
        service.inspect_direct_branch("bug-123", tmp_path)


def test_inspect_direct_branch_rejects_invalid_repository(tmp_path):
    class InvalidGit(FakeGitService):
        def validate_repository(self, repo_path):
            raise RuntimeError("not a repository")

    service = ExecutionTargetService(InvalidGit())

    with pytest.raises(ExecutionTargetError, match="Could not inspect"):
        service.inspect_direct_branch("bug-123", tmp_path)
