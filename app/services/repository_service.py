import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Literal

from app.errors import InputError
from app.schemas.bug_report import RepositoryContext
from app.tools.code_search import matched_snippet, search_keywords


logger = logging.getLogger(__name__)
SUPPORTED_EXTENSIONS = {".js", ".jsx", ".ts", ".tsx", ".vue"}
IGNORED_DIRS = {
    ".git", "node_modules", "dist", "build", ".next", "coverage", ".venv", "vendor",
}


def _git(repo_path: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", "--no-pager", "-c", "core.fsmonitor=false", "-C", str(repo_path), *args],
            check=True, capture_output=True, timeout=15,
        ).stdout.decode("utf-8")
    except FileNotFoundError as exc:
        raise InputError("Git must be installed") from exc
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
        raise InputError("Cannot inspect this local Git repository") from exc


def validate_source_folder(repo_path: Path) -> Path:
    root = repo_path.expanduser().resolve()
    if not root.is_dir():
        raise InputError("Source folder does not exist")
    return root


def _safe_file(root: Path, relative: str) -> Path | None:
    path = root / relative
    if Path(relative).is_absolute() or ".." in Path(relative).parts:
        return None
    if any(part in IGNORED_DIRS or part.startswith(".") for part in Path(relative).parts):
        return None
    if not path.resolve().is_relative_to(root):
        return None
    if any(parent.is_symlink() for parent in (path, *path.parents) if parent != root and parent.is_relative_to(root)):
        return None
    return path if path.is_file() else None


def detect_framework(root: Path, limitations: list[str]) -> Literal["react", "vue", "unknown"]:
    package_file = _safe_file(root, "package.json")
    if package_file is None:
        return "unknown"
    try:
        if package_file.stat().st_size > 512000:
            limitations.append("package.json exceeds the metadata size limit.")
            return "unknown"
        package = json.loads(package_file.read_text(encoding="utf-8"))
        dependencies = {
            **package.get("dependencies", {}), **package.get("devDependencies", {}),
        }
    except (OSError, UnicodeDecodeError, ValueError, TypeError, AttributeError):
        logger.warning("Could not read framework metadata from package.json")
        limitations.append("package.json is unreadable or invalid; framework is unknown.")
        return "unknown"
    return "react" if "react" in dependencies else "vue" if "vue" in dependencies else "unknown"


def analyze_repository(
    repo_path: Path, bug_text: str, max_files: int = 10, max_chars: int = 6000,
    max_scan_files: int = 5000, max_file_bytes: int = 512000,
) -> RepositoryContext:
    root = validate_source_folder(repo_path)
    keywords = search_keywords(bug_text)
    limitations = ["Lexical search is not a full dependency graph; only selected excerpts are analyzed."]
    framework = detect_framework(root, limitations)
    if (root / ".git").exists():
        names = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    else:
        names = []
        for current, directories, filenames in os.walk(root, topdown=True, followlinks=False):
            current_path = Path(current)
            directories[:] = sorted(
                name for name in directories
                if name not in IGNORED_DIRS and not name.startswith(".")
                and not (current_path / name).is_symlink()
            )
            for filename in sorted(filenames):
                path = current_path / filename
                if path.suffix not in SUPPORTED_EXTENSIONS:
                    continue
                relative = path.relative_to(root).as_posix()
                if _safe_file(root, relative) is not None:
                    names.append(relative)
                    if len(names) > max_scan_files:
                        break
            if len(names) > max_scan_files:
                break
        limitations.append(
            "Source folder is not a Git repository; .gitignore rules cannot be applied. "
            "Hidden and common generated directories are excluded."
        )
    candidates = []
    scanned = 0
    skipped = 0
    eligible_names = sorted({
        relative for relative in names
        if relative and Path(relative).suffix in SUPPORTED_EXTENSIONS
        and _safe_file(root, relative) is not None
    })
    scan_limit_reached = len(eligible_names) > max_scan_files
    for relative in eligible_names[:max_scan_files]:
        if Path(relative).suffix not in SUPPORTED_EXTENSIONS:
            continue
        path = _safe_file(root, relative)
        if path is None:
            continue
        scanned += 1
        try:
            match = matched_snippet(path, relative, keywords, max_chars, max_file_bytes)
        except (OSError, UnicodeDecodeError):
            logger.warning("Skipping unreadable source file: %r", relative)
            skipped += 1
            continue
        if match:
            candidates.append(match)
            candidates.sort(key=lambda item: (-item[0], item[1].path))
            del candidates[max_files:]
        else:
            skipped += 1
    if scan_limit_reached:
        limitations.append(f"Search stopped at the {max_scan_files}-file scan limit.")
    if skipped:
        limitations.append(f"{skipped} scanned files had no usable match, exceeded limits, or were unreadable.")
    if not candidates:
        limitations.append("No matching source excerpts found; code root causes cannot be established.")
    return RepositoryContext(
        framework=framework, files=[snippet for _, snippet in candidates],
        limitations=limitations,
    )
