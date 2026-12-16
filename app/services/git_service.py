import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


logger = logging.getLogger(__name__)
GIT_TIMEOUT_SECONDS = 15


class GitError(RuntimeError):
    """Base error for Git operations."""


class GitUnavailableError(GitError):
    """Git is not installed or cannot be started."""


class InvalidGitRepositoryError(GitError):
    """The supplied path is not a Git repository."""


class GitCommandError(GitError):
    """A Git command failed or timed out."""


class GitTimeoutError(GitCommandError):
    """A Git command exceeded its timeout."""


@dataclass(frozen=True)
class GitWorktree:
    path: Path
    head: str
    branch: str | None


class GitService:
    """Run a constrained set of Git operations without invoking a shell."""

    def __init__(self, timeout: int = GIT_TIMEOUT_SECONDS):
        self.timeout = timeout

    def _run(
        self,
        path: Path | None,
        args: Sequence[str],
        allowed_returncodes: tuple[int, ...] = (0,),
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = [
            "git", "--no-pager", "-c", "core.fsmonitor=false",
            "-c", "core.hooksPath=/dev/null",
        ]
        if path is not None:
            command.extend(["-C", str(path)])
        command.extend(args)
        try:
            environment = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("GIT_")
            }
            environment["GIT_TERMINAL_PROMPT"] = "0"
            result = subprocess.run(
                command,
                check=False,
                input=input_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                env=environment,
            )
        except FileNotFoundError as exc:
            raise GitUnavailableError("Git is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            logger.warning("Git command timed out")
            raise GitTimeoutError("Git command timed out") from exc
        except OSError as exc:
            logger.warning("Git command could not be started (%s)", type(exc).__name__)
            raise GitCommandError("Git command could not be started") from exc
        if result.returncode not in allowed_returncodes:
            logger.warning("Git command failed with exit code %s", result.returncode)
            raise GitCommandError("Git command failed")
        return result

    def validate_repository(self, repo_path: Path | str) -> Path:
        try:
            path = Path(repo_path).expanduser().resolve()
        except (OSError, RuntimeError, TypeError) as exc:
            raise InvalidGitRepositoryError(
                "Repository path is invalid"
            ) from exc
        if not path.is_dir():
            raise InvalidGitRepositoryError(
                "Repository path does not exist or is not a directory"
            )
        try:
            result = self._run(path, ("rev-parse", "--show-toplevel"))
        except GitTimeoutError:
            raise
        except GitCommandError as exc:
            raise InvalidGitRepositoryError("Path is not a Git repository") from exc
        return Path(result.stdout.strip()).resolve()

    def get_current_branch(self, repo_path: Path | str) -> str | None:
        path = self.validate_repository(repo_path)
        result = self._run(
            path, ("symbolic-ref", "--quiet", "--short", "HEAD"), (0, 1)
        )
        return result.stdout.strip() or None

    def get_current_commit(self, repo_path: Path | str) -> str:
        path = self.validate_repository(repo_path)
        return self._run(path, ("rev-parse", "--verify", "HEAD")).stdout.strip()

    def get_remote_url(
        self, repo_path: Path | str, remote: str = "origin"
    ) -> str:
        path = self.validate_repository(repo_path)
        if not remote or "\x00" in remote:
            raise GitCommandError("Git remote name is invalid")
        value = self._run(path, ("remote", "get-url", remote)).stdout.strip()
        if not value:
            raise GitCommandError("Git remote URL is empty")
        return value

    def get_worktree_status(self, repo_path: Path | str) -> str:
        path = self.validate_repository(repo_path)
        return self._run(
            path, ("status", "--porcelain", "--untracked-files=all")
        ).stdout

    def get_diff(self, repo_path: Path | str) -> str:
        path = self.validate_repository(repo_path)
        return self._run(
            path, ("diff", "--no-ext-diff", "--no-textconv", "--binary")
        ).stdout

    def is_tracked_file(self, repo_path: Path | str, file_path: str) -> bool:
        path = self.validate_repository(repo_path)
        result = self._run(
            path,
            ("ls-files", "--error-unmatch", "--", f":(literal){file_path}"),
            (0, 1),
        )
        return result.returncode == 0

    def get_tracked_file_mode(
        self, repo_path: Path | str, ref: str, file_path: str
    ) -> str:
        if (
            not file_path
            or Path(file_path).is_absolute()
            or ".." in Path(file_path).parts
            or "\x00" in file_path
        ):
            raise GitCommandError("Tracked file path is invalid")
        path = self.validate_repository(repo_path)
        commit = self.resolve_commit(path, ref)
        output = self._run(
            path,
            (
                "ls-tree",
                "-z",
                "--end-of-options",
                commit,
                "--",
                f":(literal){file_path}",
            ),
        ).stdout
        records = [record for record in output.split("\0") if record]
        if len(records) != 1:
            raise GitCommandError("Tracked file metadata is unavailable")
        metadata, separator, returned_path = records[0].partition("\t")
        fields = metadata.split()
        if (
            not separator
            or returned_path != file_path
            or len(fields) != 3
            or fields[1] != "blob"
            or fields[0] not in {"100644", "100755"}
        ):
            raise GitCommandError("Tracked file mode is unsupported")
        return fields[0]

    def get_changed_paths(self, repo_path: Path | str) -> set[str]:
        path = self.validate_repository(repo_path)
        output = self._run(
            path, ("diff", "--no-ext-diff", "--name-only")
        ).stdout
        return set(output.splitlines())

    def list_worktrees(self, repo_path: Path | str) -> list[GitWorktree]:
        path = self.validate_repository(repo_path)
        output = self._run(path, ("worktree", "list", "--porcelain")).stdout
        worktrees: list[GitWorktree] = []
        entry: dict[str, str] = {}
        for line in (*output.splitlines(), ""):
            if not line:
                if "worktree" in entry:
                    worktrees.append(
                        GitWorktree(
                            path=Path(entry["worktree"]),
                            head=entry.get("HEAD", ""),
                            branch=entry.get("branch", "").removeprefix("refs/heads/")
                            or None,
                        )
                    )
                entry = {}
            elif line.startswith("worktree "):
                entry["worktree"] = line.removeprefix("worktree ")
            elif line.startswith("HEAD "):
                entry["HEAD"] = line.removeprefix("HEAD ")
            elif line.startswith("branch "):
                entry["branch"] = line.removeprefix("branch ")
        return worktrees

    def branch_exists(self, repo_path: Path | str, branch_name: str) -> bool:
        path = self.validate_repository(repo_path)
        result = self._run(
            path,
            ("show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"),
            (0, 1),
        )
        return result.returncode == 0

    def is_valid_branch_name(self, branch_name: str) -> bool:
        if not branch_name or "\x00" in branch_name:
            return False
        result = self._run(
            None,
            ("check-ref-format", f"refs/heads/{branch_name}"),
            (0, 1),
        )
        return result.returncode == 0

    def resolve_commit(self, repo_path: Path | str, base_ref: str) -> str:
        path = self.validate_repository(repo_path)
        if not base_ref or "\x00" in base_ref:
            raise GitCommandError("Base ref is invalid")
        result = self._run(
            path,
            ("rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}"),
        )
        return result.stdout.strip()

    def add_worktree(
        self, repo_path: Path | str, worktree_path: Path, branch_name: str, commit: str
    ) -> None:
        path = self.validate_repository(repo_path)
        self._run(
            path,
            ("worktree", "add", "--quiet", "-b", branch_name, str(worktree_path), commit),
        )

    def remove_worktree(
        self, repo_path: Path | str, worktree_path: Path, force: bool = False
    ) -> None:
        path = self.validate_repository(repo_path)
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(str(worktree_path))
        self._run(path, args)

    def check_patch(
        self, repo_path: Path | str, patch_text: str, *, reverse: bool = False
    ) -> bool:
        path = self.validate_repository(repo_path)
        args = ["apply", "--check"]
        if reverse:
            args.append("--reverse")
        args.append("-")
        result = self._run(
            path, args, allowed_returncodes=(0, 1), input_text=patch_text
        )
        return result.returncode == 0

    def apply_patch(self, repo_path: Path | str, patch_text: str) -> None:
        path = self.validate_repository(repo_path)
        self._run(
            path,
            ("apply", "--whitespace=nowarn", "-"),
            input_text=patch_text,
        )

    def restore_paths(
        self, repo_path: Path | str, file_paths: Sequence[str]
    ) -> None:
        path = self.validate_repository(repo_path)
        if not file_paths:
            return
        safe_args = ["checkout", "--", *[f":(literal){p}" for p in file_paths]]
        self._run(path, safe_args)

    def is_ancestor(
        self,
        repo_path: Path | str,
        ancestor_ref: str,
        descendant_ref: str = "HEAD",
    ) -> bool:
        path = self.validate_repository(repo_path)
        ancestor = self.resolve_commit(path, ancestor_ref)
        descendant = self.resolve_commit(path, descendant_ref)
        result = self._run(
            path,
            ("merge-base", "--is-ancestor", ancestor, descendant),
            allowed_returncodes=(0, 1),
        )
        return result.returncode == 0
