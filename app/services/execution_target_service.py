import hashlib
from pathlib import Path
from uuid import uuid4

from app.schemas.execution_target import ExecutionTargetResponse
from app.services.git_service import GitService


class ExecutionTargetError(RuntimeError):
    """A requested code execution target is not safe to use."""


class ExecutionTargetService:
    """Resolve a local execution target without changing repository state.

    Direct-branch mode deliberately refuses dirty and detached repositories.
    It never checks out a branch, creates a worktree, stages files, or commits.
    """

    def __init__(self, git: GitService | None = None):
        self.git = git or GitService()

    def inspect_direct_branch(
        self, bug_id: str, repo_path: str | Path
    ) -> ExecutionTargetResponse:
        try:
            repository = self.git.validate_repository(repo_path)
            branch = self.git.get_current_branch(repository)
            head = self.git.get_current_commit(repository)
            status = self.git.get_worktree_status(repository)
        except Exception as exc:
            raise ExecutionTargetError(
                "Could not inspect the requested local Git repository"
            ) from exc

        if branch is None:
            raise ExecutionTargetError(
                "Direct Branch mode requires a checked-out local branch; detached HEAD is not supported"
            )
        if status.strip():
            raise ExecutionTargetError(
                "Direct Branch mode requires a clean working tree. Commit, stash, or discard existing changes first."
            )

        identity = hashlib.sha256(
            f"{bug_id}:{repository}:{branch}:{head}".encode("utf-8")
        ).hexdigest()[:16]
        return ExecutionTargetResponse(
            target_id=f"direct-{identity}-{uuid4().hex[:8]}",
            mode="direct_branch",
            bug_id=bug_id,
            repository=str(repository),
            branch_name=branch,
            base_commit=head,
            working_tree_clean=True,
            status="ready",
        )
