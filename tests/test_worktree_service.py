import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services.git_service import GitService, InvalidGitRepositoryError
from app.services.worktree_service import (
    WorktreeConflictError,
    WorktreeInputError,
    WorktreeOperationError,
    WorktreeService,
)


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()


@pytest.fixture
def committed_repo(tmp_path):
    repo = tmp_path / "source-repo"
    repo.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repo)],
        check=True,
        capture_output=True,
    )
    _git(repo, "config", "user.name", "Worktree Test")
    _git(repo, "config", "user.email", "worktree-test@example.invalid")
    (repo / "app.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "initial")
    return repo


@pytest.fixture
def service(tmp_path):
    return WorktreeService(tmp_path / "managed-worktrees")


def test_git_service_inspects_valid_repository(committed_repo):
    git = GitService()

    assert git.validate_repository(committed_repo) == committed_repo.resolve()
    assert git.get_current_branch(committed_repo) == "main"
    assert git.get_current_commit(committed_repo) == _git(committed_repo, "rev-parse", "HEAD")
    assert git.get_worktree_status(committed_repo) == ""
    assert git.branch_exists(committed_repo, "main")
    assert [item.path.resolve() for item in git.list_worktrees(committed_repo)] == [
        committed_repo.resolve()
    ]


@pytest.mark.parametrize("path_kind", ["missing", "non-git"])
def test_git_service_rejects_invalid_repository(tmp_path, path_kind):
    path = tmp_path / ("missing" if path_kind == "missing" else "plain")
    if path_kind == "non-git":
        path.mkdir()

    with pytest.raises(InvalidGitRepositoryError):
        GitService().validate_repository(path)


def test_create_rejects_dirty_repository(committed_repo, service):
    (committed_repo / "app.py").write_text("value = 2\n", encoding="utf-8")

    with pytest.raises(WorktreeConflictError, match="uncommitted changes"):
        service.create_worktree("dirty-bug", committed_repo)


def test_successful_creation_is_isolated_and_uses_expected_branch(
    committed_repo, service
):
    initial_commit = _git(committed_repo, "rev-parse", "HEAD")
    result = service.create_worktree("insurance-premium", committed_repo)
    worktree_path = Path(result["worktree_path"])

    assert result["branch_name"] == "fix/insurance-premium"
    assert result["repository"] == str(committed_repo.resolve())
    assert result["base_commit"] == initial_commit
    assert result["status"] == "created"
    assert worktree_path.is_dir()
    assert worktree_path != committed_repo
    assert not worktree_path.is_relative_to(committed_repo.resolve())
    assert _git(worktree_path, "branch", "--show-current") == "fix/insurance-premium"
    assert _git(worktree_path, "rev-parse", "HEAD") == initial_commit
    assert _git(committed_repo, "branch", "--show-current") == "main"
    assert _git(committed_repo, "status", "--porcelain") == ""


def test_existing_branch_is_rejected(committed_repo, service):
    _git(committed_repo, "branch", "fix/already-taken")

    with pytest.raises(WorktreeConflictError, match="Branch already exists"):
        service.create_worktree("already-taken", committed_repo)


def test_existing_worktree_path_is_rejected(committed_repo, service):
    path = service._worktree_path(committed_repo.resolve(), "reserved")
    path.mkdir(parents=True)

    with pytest.raises(WorktreeConflictError, match="Worktree path already exists"):
        service.create_worktree("reserved", committed_repo)


def test_service_rejects_bug_id_path_traversal(committed_repo, service):
    with pytest.raises(WorktreeInputError, match="safe path segment"):
        service.create_worktree("../escape", committed_repo)


def test_worktree_root_inside_repository_is_rejected_without_writing(committed_repo):
    root = committed_repo / "managed-worktrees"
    service = WorktreeService(root)

    with pytest.raises(WorktreeInputError, match="outside the target repository"):
        service.create_worktree("unsafe-root", committed_repo)

    assert not root.exists()
    assert _git(committed_repo, "status", "--porcelain") == ""


def test_invalid_branch_name_is_rejected(committed_repo, service):
    with pytest.raises(WorktreeInputError, match="Branch name is invalid"):
        service.create_worktree(
            "invalid-branch", committed_repo, branch_name="invalid branch"
        )


def test_invalid_base_commit_is_rejected(committed_repo, service):
    with pytest.raises(WorktreeInputError, match="Base ref"):
        service.create_worktree("invalid-base", committed_repo, base_ref="missing-ref")


def test_worktree_is_created_from_requested_commit(committed_repo, service):
    first_commit = _git(committed_repo, "rev-parse", "HEAD")
    (committed_repo / "app.py").write_text("value = 2\n", encoding="utf-8")
    _git(committed_repo, "commit", "-am", "second")

    result = service.create_worktree(
        "pinned-base", committed_repo, base_ref=first_commit
    )

    assert result["base_commit"] == first_commit
    assert _git(Path(result["worktree_path"]), "rev-parse", "HEAD") == first_commit


def test_cleanup_removes_worktree_but_keeps_branch(committed_repo, service):
    result = service.create_worktree("cleanup-me", committed_repo)
    path = Path(result["worktree_path"])

    cleaned = service.cleanup_worktree(committed_repo, path)

    assert cleaned == {"worktree_path": str(path), "status": "removed"}
    assert not path.exists()
    assert service.git.branch_exists(committed_repo, "fix/cleanup-me")


def test_cleanup_rejects_dirty_worktree(committed_repo, service):
    result = service.create_worktree("dirty-cleanup", committed_repo)
    path = Path(result["worktree_path"])
    (path / "app.py").write_text("uncommitted = True\n", encoding="utf-8")

    with pytest.raises(WorktreeConflictError, match="uncommitted changes"):
        service.cleanup_worktree(committed_repo, path)

    assert path.is_dir()


def test_cleanup_rejects_unmanaged_path(committed_repo, service, tmp_path):
    unmanaged = service.worktree_root / "foreign"
    unmanaged.mkdir(parents=True)

    with pytest.raises(WorktreeConflictError, match="not managed"):
        service.cleanup_worktree(committed_repo, unmanaged)


def test_cleanup_rejects_path_alias_outside_worktree_root(
    committed_repo, service, tmp_path
):
    result = service.create_worktree("aliased", committed_repo)
    alias = tmp_path / "outside-link"
    alias.symlink_to(result["worktree_path"], target_is_directory=True)

    with pytest.raises(WorktreeInputError, match="inside the configured"):
        service.cleanup_worktree(committed_repo, alias)


def test_creation_rolls_back_worktree_but_preserves_created_branch(
    committed_repo, service, monkeypatch
):
    def fail_manifest(*args, **kwargs):
        raise WorktreeOperationError("test manifest failure")

    monkeypatch.setattr(service, "_write_manifest", fail_manifest)

    with pytest.raises(WorktreeOperationError, match="test manifest failure"):
        service.create_worktree("rollback", committed_repo)

    path = service._worktree_path(committed_repo.resolve(), "rollback")
    assert not path.exists()
    assert service.git.branch_exists(committed_repo, "fix/rollback")
    assert _git(committed_repo, "branch", "--show-current") == "main"


def test_manifest_directory_failure_rolls_back_partial_creation(
    committed_repo, service
):
    service.worktree_root.mkdir(parents=True)
    (service.worktree_root / ".metadata").write_text("not a directory")

    with pytest.raises(WorktreeOperationError, match="ownership"):
        service.create_worktree("manifest-failure", committed_repo)

    path = service._worktree_path(committed_repo.resolve(), "manifest-failure")
    assert not path.exists()
    assert service.git.branch_exists(committed_repo, "fix/manifest-failure")


def test_concurrent_creation_for_same_bug_has_one_winner(committed_repo, service):
    def create():
        try:
            return service.create_worktree("concurrent", committed_repo)
        except WorktreeConflictError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: create(), range(2)))

    assert sum(isinstance(result, dict) for result in results) == 1
    assert sum(isinstance(result, WorktreeConflictError) for result in results) == 1


def test_worktree_api_create_and_cleanup(committed_repo, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "worktree_root", tmp_path / "api-worktrees")
    with TestClient(app) as client:
        created = client.post(
            "/api/fixes/worktrees",
            json={"bug_id": "api-bug", "repo_path": str(committed_repo)},
        )
        assert created.status_code == 201
        response = created.json()
        assert response["branch_name"] == "fix/api-bug"
        assert response["base_commit"] == _git(committed_repo, "rev-parse", "HEAD")

        cleaned = client.request(
            "DELETE",
            "/api/fixes/worktrees",
            json={
                "repo_path": str(committed_repo),
                "worktree_path": response["worktree_path"],
            },
        )

    assert cleaned.status_code == 200
    assert cleaned.json()["status"] == "removed"


def test_api_maps_worktree_conflicts_to_http_409(committed_repo, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "worktree_root", tmp_path / "api-worktrees")
    (committed_repo / "app.py").write_text("dirty = True\n", encoding="utf-8")

    with TestClient(app) as client:
        response = client.post(
            "/api/fixes/worktrees",
            json={"bug_id": "dirty-api", "repo_path": str(committed_repo)},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "Repository has uncommitted changes"
