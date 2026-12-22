from pathlib import Path
import subprocess

import pytest
from app.services.git_service import InvalidGitRepositoryError
from fastapi.testclient import TestClient

from app.api import execution_target_routes
from app.config import settings
from app.main import app
from app.services.execution_target_service import (
    ExecutionTargetError,
    ExecutionTargetService,
)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def make_repo(path: Path, branch: str = "feature/local-fix") -> Path:
    path.mkdir(parents=True)
    _git_init = subprocess.run(
        ["git", "init", "-b", branch, str(path)],
        check=True, capture_output=True, text=True,
    )
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.invalid")
    (path / "README.md").write_text("fixture\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial")
    return path.resolve()


def test_inspect_direct_branch_is_deterministic_and_read_only(tmp_path):
    repo = make_repo(tmp_path / "repo")
    service = ExecutionTargetService(allowed_repo_roots=str(tmp_path))
    before = _git(repo, "status", "--porcelain")
    first = service.inspect_direct_branch("bug-123", repo)
    second = service.inspect_direct_branch("bug-123", repo)
    assert first == second
    assert first.branch_name == "feature/local-fix"
    assert first.base_commit == _git(repo, "rev-parse", "HEAD")
    assert first.target_id == second.target_id
    assert _git(repo, "status", "--porcelain") == before


def test_rejects_dirty_repository(tmp_path):
    repo = make_repo(tmp_path / "repo")
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    service = ExecutionTargetService(allowed_repo_roots=str(tmp_path))
    with pytest.raises(ExecutionTargetError):
        service.inspect_direct_branch("bug-123", repo)


def test_rejects_detached_head(tmp_path):
    repo = make_repo(tmp_path / "repo")
    _git(repo, "checkout", "--detach", "HEAD")
    service = ExecutionTargetService(allowed_repo_roots=str(tmp_path))
    with pytest.raises(ExecutionTargetError):
        service.inspect_direct_branch("bug-123", repo)


def test_empty_allowlist_denies_all_repositories(tmp_path):
    repo = make_repo(tmp_path / "repo")
    service = ExecutionTargetService(allowed_repo_roots="")
    with pytest.raises(InvalidGitRepositoryError):
        service.inspect_direct_branch("bug-123", repo)


def test_rejects_protected_branch(tmp_path):
    repo = make_repo(tmp_path / "repo", branch="main")
    service = ExecutionTargetService(allowed_repo_roots=str(tmp_path))
    with pytest.raises(ExecutionTargetError):
        service.inspect_direct_branch("bug-123", repo)


@pytest.fixture
def api_client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "workflow_approval_token", type(settings.workflow_approval_token)("test-token"))
    monkeypatch.setattr(settings, "api_allowed_repo_roots", str(tmp_path))
    monkeypatch.setattr(settings, "api_protected_branches", "main,master")
    with TestClient(app) as client:
        yield client


def test_inspect_route_requires_operator_token(api_client, tmp_path):
    repo = make_repo(tmp_path / "repo")
    response = api_client.post(
        "/api/fixes/execution-targets/inspect",
        json={"bug_id": "bug-123", "repo_path": str(repo)},
    )
    assert response.status_code == 401


def test_inspect_route_rejects_repository_outside_allowlist(api_client, tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    repo = make_repo(outside / "repo")
    response = api_client.post(
        "/api/fixes/execution-targets/inspect",
        headers={"Authorization": "Bearer test-token"},
        json={"bug_id": "bug-123", "repo_path": str(repo)},
    )
    assert response.status_code == 400


def test_inspect_route_rejects_protected_branch(api_client, tmp_path):
    repo = make_repo(tmp_path / "protected", branch="master")
    response = api_client.post(
        "/api/fixes/execution-targets/inspect",
        headers={"Authorization": "Bearer test-token"},
        json={"bug_id": "bug-123", "repo_path": str(repo)},
    )
    assert response.status_code == 409
