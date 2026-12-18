import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from app.services.git_service import (
    GitCommandError,
    GitService,
    InvalidGitRepositoryError,
)


class DirectBranchError(RuntimeError):
    """A direct-branch execution target is unsafe or no longer valid."""


class DirectBranchService:
    """Create and verify sessions against an already checked-out local branch.

    This service never checks out, creates, commits, or pushes a branch.
    """

    def __init__(
        self,
        workspace_dir: Path | str,
        git: GitService | None = None,
    ):
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()
        self.session_dir = self.workspace_dir / "direct-branch-sessions"
        self.lock_dir = self.workspace_dir / "direct-branch-locks"
        self.git = git or GitService()

    def create_session(
        self, bug_id: str, repository_path: Path | str
    ) -> dict[str, str]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", bug_id):
            raise DirectBranchError("Bug ID must be a safe path segment")
        try:
            repository = self.git.validate_repository(repository_path)
            branch = self.git.get_current_branch(repository)
            head = self.git.get_current_commit(repository)
            status = self.git.get_worktree_status(repository)
        except (InvalidGitRepositoryError, GitCommandError) as exc:
            raise DirectBranchError("Repository Git state could not be verified") from exc

        if branch is None:
            raise DirectBranchError("Detached HEAD is not supported in direct-branch mode")
        if status:
            raise DirectBranchError(
                "Direct-branch mode requires a clean working tree before execution"
            )

        session_id = str(uuid4())
        record = {
            "session_id": session_id,
            "bug_id": bug_id,
            "execution_mode": "direct_branch",
            "repository_path": str(repository),
            "branch_name": branch,
            "source_commit": head,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "active",
        }
        self._write_session(record)
        return record

    def get_session(self, session_id: str) -> dict[str, str]:
        if not re.fullmatch(r"[0-9a-f-]{36}", session_id):
            raise DirectBranchError("Execution session ID is invalid")
        path = self.session_dir / f"{session_id}.json"
        if path.is_symlink() or not path.is_file():
            raise DirectBranchError("Direct-branch execution session was not found")
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise DirectBranchError("Execution session record is unreadable") from exc
        if not isinstance(record, dict) or record.get("session_id") != session_id:
            raise DirectBranchError("Execution session record is invalid")
        return record

    def verify_session(self, session_id: str, require_clean: bool = False) -> dict[str, str]:
        record = self.get_session(session_id)
        repository = Path(record["repository_path"])
        try:
            root = self.git.validate_repository(repository)
            branch = self.git.get_current_branch(root)
            head = self.git.get_current_commit(root)
            status = self.git.get_worktree_status(root)
        except (KeyError, InvalidGitRepositoryError, GitCommandError) as exc:
            raise DirectBranchError("Execution repository is no longer available") from exc

        if root != repository:
            raise DirectBranchError("Repository root changed after session creation")
        if branch != record.get("branch_name"):
            raise DirectBranchError("Checked-out branch changed during execution")
        if head != record.get("source_commit"):
            raise DirectBranchError("Repository HEAD changed during execution")
        if require_clean and status:
            raise DirectBranchError("Repository contains unexpected changes")
        return record

    @contextmanager
    def modification_lock(self, repository_path: Path | str) -> Iterator[None]:
        repository = self.git.validate_repository(repository_path)
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(str(repository).encode("utf-8")).hexdigest()
        lock_path = self.lock_dir / f"{key}.lock"
        with lock_path.open("a", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _write_session(self, record: dict[str, str]) -> None:
        self.session_dir.mkdir(parents=True, exist_ok=True)
        destination = self.session_dir / f"{record['session_id']}.json"
        temporary_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.session_dir,
                prefix=".session-",
                delete=False,
            ) as handle:
                temporary_name = handle.name
                json.dump(record, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, destination)
        except OSError as exc:
            if temporary_name and os.path.exists(temporary_name):
                os.unlink(temporary_name)
            raise DirectBranchError("Could not persist execution session") from exc
