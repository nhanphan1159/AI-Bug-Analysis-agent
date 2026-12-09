import fcntl
import json
import logging
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


_BUG_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
logger = logging.getLogger(__name__)


class ArtifactStoreError(RuntimeError):
    """A Phase 3 artifact could not be accessed safely."""


class FixArtifactStore:
    def __init__(self, workspace_dir: Path | str):
        self.root_input = Path(workspace_dir).expanduser().absolute()
        self.root = self.root_input.resolve()

    def ensure_outside(self, worktree: Path | str) -> None:
        target = Path(worktree).resolve()
        if self.root == target or self.root.is_relative_to(target):
            raise ArtifactStoreError(
                "Phase 3 artifacts must be saved outside the target worktree"
            )

    def _directory(self, category: str, bug_id: str) -> Path:
        if not _BUG_ID.fullmatch(bug_id):
            raise ArtifactStoreError("Bug ID is not a safe path segment")
        if not re.fullmatch(r"[a-z-]+", category):
            raise ArtifactStoreError("Artifact category is invalid")
        if self.root_input.is_symlink():
            raise ArtifactStoreError("Workspace directory must not be a symlink")
        category_dir = self.root / category
        if category_dir.is_symlink():
            raise ArtifactStoreError("Artifact directory must not be a symlink")
        bug_dir = category_dir / bug_id
        if bug_dir.is_symlink():
            raise ArtifactStoreError("Bug artifact directory must not be a symlink")
        try:
            category_dir.mkdir(parents=True, exist_ok=True)
            bug_dir.mkdir(exist_ok=True)
            bug_dir.resolve().relative_to(self.root)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ArtifactStoreError("Artifact directory is inaccessible") from exc
        return bug_dir

    def write_json(
        self, category: str, bug_id: str, name: str, payload: dict[str, Any]
    ) -> Path:
        if Path(name).name != name or name in {"", ".", ".."}:
            raise ArtifactStoreError("Artifact filename is invalid")
        directory = self._directory(category, bug_id)
        destination = directory / name
        if destination.is_symlink():
            raise ArtifactStoreError("Artifact path must not be a symlink")
        temporary_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=directory,
                prefix=".artifact-",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = temporary.name
                json.dump(payload, temporary, ensure_ascii=False, indent=2)
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, destination)
        except OSError as exc:
            if temporary_path and os.path.exists(temporary_path):
                try:
                    os.unlink(temporary_path)
                except OSError:
                    logger.warning("Could not remove temporary Phase 3 artifact")
            raise ArtifactStoreError("Could not save artifact") from exc
        return destination

    @contextmanager
    def lock(self, category: str, bug_id: str) -> Iterator[None]:
        directory = self._directory(category, bug_id)
        lock_path = directory / ".artifact.lock"
        if lock_path.is_symlink():
            raise ArtifactStoreError("Artifact lock must not be a symlink")
        try:
            with lock_path.open("a", encoding="utf-8") as lock_file:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError as exc:
            raise ArtifactStoreError("Could not lock artifact directory") from exc

    def write_text(
        self, category: str, bug_id: str, name: str, content: str
    ) -> Path:
        if Path(name).name != name or name in {"", ".", ".."}:
            raise ArtifactStoreError("Artifact filename is invalid")
        directory = self._directory(category, bug_id)
        destination = directory / name
        if destination.is_symlink():
            raise ArtifactStoreError("Artifact path must not be a symlink")
        temporary_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=directory,
                prefix=".artifact-",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = temporary.name
                temporary.write(content)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, destination)
        except OSError as exc:
            if temporary_path and os.path.exists(temporary_path):
                try:
                    os.unlink(temporary_path)
                except OSError:
                    logger.warning("Could not remove temporary Phase 3 artifact")
            raise ArtifactStoreError("Could not save artifact") from exc
        return destination

    def artifact_path(self, category: str, bug_id: str, name: str) -> Path:
        if Path(name).name != name or name in {"", ".", ".."}:
            raise ArtifactStoreError("Artifact filename is invalid")
        destination = self._directory(category, bug_id) / name
        if destination.is_symlink():
            raise ArtifactStoreError("Artifact path must not be a symlink")
        return destination

    def read_json(self, path: Path | str) -> dict[str, Any]:
        target = Path(path)
        if target.is_symlink() or not target.is_file():
            raise ArtifactStoreError("Artifact does not exist")
        try:
            target.resolve().relative_to(self.root)
            value = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, RuntimeError) as exc:
            raise ArtifactStoreError("Artifact is unreadable") from exc
        if not isinstance(value, dict):
            raise ArtifactStoreError("Artifact contents are invalid")
        return value

    def files(self, category: str, bug_id: str) -> list[Path]:
        directory = self._directory(category, bug_id)
        return sorted(
            (item for item in directory.glob("*.json") if not item.is_symlink()),
            key=lambda item: item.name,
        )

    def plan_path(self, bug_id: str, plan_id: str) -> Path:
        if not re.fullmatch(r"[A-Fa-f0-9-]{36}", plan_id):
            raise ArtifactStoreError("Plan ID is invalid")
        for path in self.files("fix-plans", bug_id):
            payload = self.read_json(path)
            if payload.get("plan_id") == plan_id:
                return path
        raise ArtifactStoreError("Fix plan does not exist")

    def latest_plan_path(self, bug_id: str) -> Path:
        paths = self.files("fix-plans", bug_id)
        if not paths:
            raise ArtifactStoreError("No fix plan exists for this bug")
        return max(
            paths,
            key=lambda path: int(self.read_json(path).get("plan_version", 0)),
        )

    def latest_report_path(self, category: str, bug_id: str) -> Path:
        paths = self.files(category, bug_id)
        if not paths:
            raise ArtifactStoreError(f"No {category} artifact exists for this bug")
        return max(paths, key=lambda path: path.stat().st_mtime_ns)
