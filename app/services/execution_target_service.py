import hashlib
from pathlib import Path

from app.config import settings
from app.schemas.execution_target import ExecutionTargetResponse
from app.services.git_service import (
    GitCommandError,
    GitService,
    GitTimeoutError,
    GitUnavailableError,
    InvalidGitRepositoryError,
)


class ExecutionTargetError(RuntimeError):
    """The requested repository or execution target is not safe."""


class ExecutionTargetService:
    """Inspect a local branch without changing repository state.

    This inspection is read-only. Any later execution step MUST re-check the
    current branch, HEAD commit and working-tree state immediately before acting;
    target_id is an identity key, not an execution authorization or lock.
    """

    def __init__(
        self,
        git: GitService | None = None,
        allowed_repo_roots: str | None = None,
        protected_branches: str | None = None,
    ):
        self.git = git or GitService()
        self.allowed_repo_roots = (
            settings.api_allowed_repo_roots
            if allowed_repo_roots is None else allowed_repo_roots
        )
        self.protected_branches = (
            settings.api_protected_branches
            if protected_branches is None else protected_branches
        )

    def _validate_allowed_root(self, repository: Path) -> None:
        configured = [
            Path(item.strip()).expanduser().resolve()
            for item in self.allowed_repo_roots.split(",")
            if item.strip()
        ]
        if not configured or not any(
            repository == root or root in repository.parents for root in configured
        ):
            raise InvalidGitRepositoryError("Repository is outside allowed roots")

    def inspect_direct_branch(
        self, bug_id: str, repo_path: str | Path
    ) -> ExecutionTargetResponse:
        try:
            repository = self.git.validate_repository(repo_path)
            self._validate_allowed_root(repository)
        except (GitUnavailableError, GitTimeoutError, InvalidGitRepositoryError):
            raise
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            raise InvalidGitRepositoryError("Repository path is invalid") from exc

        try:
            branch = self.git.get_current_branch(repository)
            head = self.git.get_current_commit(repository)
            status = self.git.get_worktree_status(repository)
        except (GitUnavailableError, GitTimeoutError):
            raise
        except GitCommandError as exc:
            raise ExecutionTargetError("Repository state is not safe to inspect") from exc

        if branch is None:
            raise ExecutionTargetError("A checked-out branch is required")
        protected = {
            item.strip().casefold()
            for item in self.protected_branches.split(",")
            if item.strip()
        }
        if branch.casefold() in protected:
            raise ExecutionTargetError("The current branch is protected")
        if status.strip():
            raise ExecutionTargetError("The working tree is not clean")

        identity = hashlib.sha256(
            f"{bug_id}:{repository}:{branch}:{head}".encode("utf-8")
        ).hexdigest()[:24]
        return ExecutionTargetResponse(
            target_id=f"direct-{identity}",
            mode="direct_branch",
            bug_id=bug_id,
            repository=str(repository),
            branch_name=branch,
            base_commit=head,
            working_tree_clean=True,
            status="ready",
        )
