import fcntl
import hashlib
import json
import logging
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.services.git_service import (
    GitCommandError,
    GitError,
    GitService,
    GitTimeoutError,
    GitUnavailableError,
    InvalidGitRepositoryError,
)


logger = logging.getLogger(__name__)


class WorktreeError(RuntimeError):
    """Base error for worktree operations."""


class WorktreeInputError(WorktreeError):
    """A request contains an invalid repository, ref, or branch."""


class WorktreeConflictError(WorktreeError):
    """The requested operation conflicts with existing repository state."""


class WorktreeNotFoundError(WorktreeError):
    """The requested managed worktree does not exist."""


class WorktreeOperationError(WorktreeError):
    """A worktree operation could not be completed safely."""


class WorktreeService:
    """Create and clean up application-managed Git worktrees."""

    def __init__(self, worktree_root: Path | str, git_service: GitService | None = None):
        self.worktree_root = Path(worktree_root).expanduser().resolve()
        self.git = git_service or GitService()

    @contextmanager
    def _operation_lock(self, repo_path: Path | str) -> Iterator[Path]:
        try:
            repo_root = self.git.validate_repository(repo_path)
        except InvalidGitRepositoryError as exc:
            raise WorktreeInputError(str(exc)) from exc
        if self.worktree_root == repo_root or self.worktree_root.is_relative_to(repo_root):
            raise WorktreeInputError(
                "Configured worktree root must be outside the target repository"
            )
        try:
            self.worktree_root.mkdir(parents=True, exist_ok=True)
            lock_path = self.worktree_root / ".manager.lock"
            lock_file = lock_path.open("a", encoding="utf-8")
        except OSError as exc:
            raise WorktreeOperationError(
                "Configured worktree root is not accessible"
            ) from exc
        with lock_file:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            except OSError as exc:
                raise WorktreeOperationError(
                    "Could not lock the configured worktree root"
                ) from exc
            try:
                yield repo_root
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _worktree_path(self, repo_root: Path, bug_id: str) -> Path:
        repo_key = hashlib.sha256(str(repo_root).encode("utf-8")).hexdigest()[:12]
        candidate = (self.worktree_root / f"{repo_root.name}-{repo_key}" / bug_id)
        try:
            candidate = candidate.resolve()
            candidate.relative_to(self.worktree_root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorktreeInputError(
                "Worktree path must remain inside the configured worktree root"
            ) from exc
        if (
            candidate == repo_root
            or candidate.is_relative_to(repo_root)
            or repo_root.is_relative_to(candidate)
        ):
            raise WorktreeInputError(
                "Worktree directory must be outside the target repository"
            )
        return candidate

    def _manifest_path(self, worktree_path: Path) -> Path:
        key = hashlib.sha256(str(worktree_path).encode("utf-8")).hexdigest()
        return self.worktree_root / ".metadata" / f"{key}.json"

    def _write_manifest(
        self,
        worktree_path: Path,
        repo_root: Path,
        bug_id: str,
        branch_name: str,
        base_commit: str,
        source_branch: str | None = None,
    ) -> None:
        directory = self.worktree_root / ".metadata"
        temporary_path: str | None = None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            manifest_path = self._manifest_path(worktree_path)
            payload = {
                "repository": str(repo_root),
                "worktree_path": str(worktree_path),
                "bug_id": bug_id,
                "branch_name": branch_name,
                "base_commit": base_commit,
                "source_branch": source_branch or "",
            }
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, prefix=".manifest-",
                delete=False,
            ) as temporary:
                temporary_path = temporary.name
                json.dump(payload, temporary)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, manifest_path)
        except OSError as exc:
            if temporary_path and os.path.exists(temporary_path):
                try:
                    os.unlink(temporary_path)
                except OSError:
                    logger.warning("Could not remove temporary worktree metadata")
            raise WorktreeOperationError(
                "Could not record worktree ownership"
            ) from exc

    def _read_manifest(self, worktree_path: Path) -> dict[str, str]:
        manifest_path = self._manifest_path(worktree_path)
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise WorktreeConflictError(
                "Worktree is not managed by this application"
            )
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise WorktreeOperationError(
                "Worktree ownership record is unreadable"
            ) from exc
        if not isinstance(manifest, dict):
            raise WorktreeConflictError(
                "Worktree is not managed by this application"
            )
        return manifest

    def _matching_worktree(self, repo_root: Path, worktree_path: Path):
        return next(
            (
                worktree
                for worktree in self.git.list_worktrees(repo_root)
                if worktree.path.resolve() == worktree_path
            ),
            None,
        )

    def create_worktree(
        self,
        bug_id: str,
        repo_path: Path | str,
        branch_name: str | None = None,
        base_ref: str = "HEAD",
    ) -> dict[str, str]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", bug_id):
            raise WorktreeInputError("Bug ID must be a safe path segment")
        with self._operation_lock(repo_path) as repo_root:
            if self.git.get_worktree_status(repo_root):
                raise WorktreeConflictError(
                    "Repository has uncommitted changes"
                )

            branch = f"fix/{bug_id}" if branch_name is None else branch_name
            if not self.git.is_valid_branch_name(branch):
                raise WorktreeInputError("Branch name is invalid")
            if self.git.branch_exists(repo_root, branch):
                raise WorktreeConflictError("Branch already exists")

            try:
                base_commit = self.git.resolve_commit(repo_root, base_ref)
            except GitTimeoutError as exc:
                raise WorktreeOperationError(
                    "Git timed out while resolving the base ref"
                ) from exc
            except GitCommandError as exc:
                raise WorktreeInputError(
                    "Base ref does not resolve to a commit"
                ) from exc

            worktree_path = self._worktree_path(repo_root, bug_id)
            if worktree_path.exists() or worktree_path.is_symlink():
                raise WorktreeConflictError("Worktree path already exists")
            if self._matching_worktree(repo_root, worktree_path):
                raise WorktreeConflictError("Worktree path is already registered")

            source_branch = self.git.get_current_branch(repo_root)
            try:
                self.git.add_worktree(repo_root, worktree_path, branch, base_commit)
                created_worktree = self._matching_worktree(repo_root, worktree_path)
                if (
                    created_worktree is None
                    or created_worktree.branch != branch
                    or created_worktree.head != base_commit
                ):
                    raise WorktreeOperationError(
                        "Created worktree failed verification"
                    )
                self._write_manifest(
                    worktree_path,
                    repo_root,
                    bug_id,
                    branch,
                    base_commit,
                    source_branch=source_branch,
                )
            except (GitCommandError, GitUnavailableError, WorktreeOperationError) as exc:
                self._rollback_created_worktree(
                    repo_root, worktree_path, branch, base_commit
                )
                if isinstance(exc, WorktreeOperationError):
                    raise
                if isinstance(exc, GitUnavailableError):
                    raise
                raise WorktreeOperationError(
                    "Git could not create the requested worktree"
                ) from exc

            logger.info("Created managed worktree for bug %s", bug_id)
            return {
                "bug_id": bug_id,
                "repository": str(repo_root),
                "branch_name": branch,
                "worktree_path": str(worktree_path),
                "base_commit": base_commit,
                "status": "created",
            }

    def get_managed_worktree(
        self, repo_path: Path | str, bug_id: str
    ) -> dict[str, str] | None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", bug_id):
            raise WorktreeInputError("Bug ID must be a safe path segment")
        repo_root = self.git.validate_repository(repo_path)
        worktree_path = self._worktree_path(repo_root, bug_id)
        if not worktree_path.exists():
            return None
        return self.inspect_managed_worktree(
            repo_root, worktree_path, bug_id
        )

    def _rollback_created_worktree(
        self,
        repo_root: Path,
        worktree_path: Path,
        branch_name: str,
        base_commit: str,
    ) -> None:
        try:
            worktree = self._matching_worktree(repo_root, worktree_path)
            if (
                worktree is not None
                and worktree.branch == branch_name
                and worktree.head == base_commit
            ):
                self.git.remove_worktree(repo_root, worktree_path, force=True)
                logger.warning("Rolled back incomplete managed worktree creation")
        except GitError:
            logger.error("Could not roll back incomplete worktree creation")

    def inspect_managed_worktree(
        self,
        repo_path: Path | str,
        worktree_path: Path | str,
        bug_id: str,
    ) -> dict[str, str]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", bug_id):
            raise WorktreeInputError("Bug ID must be a safe path segment")

        with self._operation_lock(repo_path) as repo_root:
            try:
                supplied_path = Path(
                    os.path.abspath(Path(worktree_path).expanduser())
                )
                supplied_path.relative_to(self.worktree_root)
                requested_path = supplied_path.resolve(strict=True)
                requested_path.relative_to(self.worktree_root)
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise WorktreeInputError(
                    "Worktree path must exist inside the configured worktree root"
                ) from exc

            if requested_path != self._worktree_path(repo_root, bug_id):
                raise WorktreeInputError(
                    "Worktree path does not match the requested bug ID"
                )
            manifest = self._read_manifest(requested_path)
            if (
                manifest.get("repository") != str(repo_root)
                or manifest.get("worktree_path") != str(requested_path)
                or manifest.get("bug_id") != bug_id
            ):
                raise WorktreeConflictError(
                    "Worktree is not managed for this bug and repository"
                )

            worktree = self._matching_worktree(repo_root, requested_path)
            if (
                worktree is None
                or worktree.branch != manifest.get("branch_name")
                or worktree.head != manifest.get("base_commit")
            ):
                raise WorktreeConflictError(
                    "Managed worktree registration does not match Git state"
                )
            return manifest

    def inspect_managed_worktree_by_path(
        self,
        worktree_path: Path | str,
        bug_id: str,
    ) -> dict[str, str]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", bug_id):
            raise WorktreeInputError("Bug ID must be a safe path segment")

        try:
            supplied_path = Path(
                os.path.abspath(Path(worktree_path).expanduser())
            )
            supplied_path.relative_to(self.worktree_root)
            requested_path = supplied_path.resolve(strict=True)
            requested_path.relative_to(self.worktree_root)
        except FileNotFoundError as exc:
            raise WorktreeNotFoundError("Managed worktree does not exist") from exc
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise WorktreeInputError(
                "Worktree path must exist inside the configured worktree root"
            ) from exc

        if not requested_path.is_dir():
            raise WorktreeNotFoundError("Managed worktree does not exist")
        manifest_path = self._manifest_path(requested_path)
        if not manifest_path.exists():
            raise WorktreeNotFoundError("No managed worktree found at the supplied path")
        manifest = self._read_manifest(requested_path)
        repo_path = manifest.get("repository")
        if not isinstance(repo_path, str) or not repo_path:
            raise WorktreeOperationError("Worktree ownership record is incomplete")
        return self.inspect_managed_worktree(
            repo_path,
            requested_path,
            bug_id,
        )

    def cleanup_worktree(
        self,
        repo_path: Path | str,
        worktree_path: Path | str,
        force: bool = False,
    ) -> dict[str, str]:
        with self._operation_lock(repo_path) as repo_root:
            try:
                supplied_path = Path(os.path.abspath(Path(worktree_path).expanduser()))
                supplied_path.relative_to(self.worktree_root)
                requested_path = supplied_path.resolve(strict=True)
                requested_path.relative_to(self.worktree_root)
            except (OSError, RuntimeError, ValueError) as exc:
                raise WorktreeInputError(
                    "Worktree path must exist inside the configured worktree root"
                ) from exc

            manifest = self._read_manifest(requested_path)
            if (
                manifest.get("repository") != str(repo_root)
                or manifest.get("worktree_path") != str(requested_path)
            ):
                raise WorktreeConflictError(
                    "Worktree is not managed for this repository"
                )

            worktree = self._matching_worktree(repo_root, requested_path)
            if (
                worktree is None
                or worktree.branch != manifest.get("branch_name")
                or worktree.head != manifest.get("base_commit")
            ):
                raise WorktreeConflictError(
                    "Managed worktree registration does not match Git state"
                )

            if not force and self.git.get_worktree_status(requested_path):
                raise WorktreeConflictError(
                    "Worktree has uncommitted changes; cleanup was not performed"
                )

            try:
                self.git.remove_worktree(repo_root, requested_path, force=force)
                self._manifest_path(requested_path).unlink()
            except (GitCommandError, GitUnavailableError, OSError) as exc:
                raise WorktreeOperationError(
                    "Could not remove the managed worktree"
                ) from exc

            logger.info("Removed managed worktree")
            return {
                "worktree_path": str(requested_path),
                "status": "removed",
            }
