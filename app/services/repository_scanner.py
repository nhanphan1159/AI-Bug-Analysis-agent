import json
import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pathspec import PathSpec

from app.errors import InputError
from app.schemas.code_intelligence import RepositoryScan, RepositoryStatistics, SkippedFile
from app.services.repository_service import validate_source_folder


logger = logging.getLogger(__name__)
SOURCE_EXTENSIONS = {".js", ".jsx", ".ts", ".tsx", ".vue"}
MAX_CONFIG_FILES = 500
IGNORED_DIRECTORIES = {
    ".git", ".next", ".nuxt", ".output", ".pytest_cache", ".ruff_cache",
    ".turbo", ".venv", ".vite", "__pycache__", "build", "coverage", "dist",
    "node_modules", "storybook-static", "vendor", "venv",
}
CONFIG_NAMES = {
    "babel.config.js", "babel.config.cjs", "babel.config.mjs",
    "eslint.config.js", "eslint.config.mjs", "jsconfig.json",
    "next.config.js", "next.config.mjs", "package.json",
    "postcss.config.js", "prettier.config.js", "tailwind.config.js",
    "vite.config.js", "vitest.config.js", "vue.config.js", "webpack.config.js",
}


@dataclass(frozen=True)
class SourceDocument:
    file_path: str
    content: str


@dataclass(frozen=True)
class ScannedRepository:
    metadata: RepositoryScan
    source_documents: list[SourceDocument]


def _is_config(name: str) -> bool:
    return (
        name in CONFIG_NAMES
        or name.startswith((".eslintrc.", "tsconfig", "vite.config.", "vitest.config.", "next.config.",
                            "webpack.config.", "babel.config.", "nuxt.config.",
                            "vue.config.", "jest.config.", "eslint.config.",
                            "postcss.config.", "tailwind.config."))
        and name.endswith((".json", ".js", ".cjs", ".mjs", ".ts"))
    )


def _git_file_list(root: Path) -> list[str] | None:
    if not (root / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "--no-pager", "-c", "core.fsmonitor=false", "-C", str(root),
             "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            check=True, capture_output=True, timeout=15,
        )
    except FileNotFoundError as exc:
        raise InputError("Git must be installed to scan this repository") from exc
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise InputError("Cannot list files in this Git repository") from exc
    try:
        return result.stdout.decode("utf-8").split("\0")
    except UnicodeDecodeError as exc:
        raise InputError("Git returned an invalid file listing") from exc


def _root_ignore_spec(root: Path, limitations: list[str]) -> PathSpec | None:
    ignore_file = root / ".gitignore"
    try:
        if not ignore_file.is_file() or ignore_file.stat().st_size > 256_000:
            return None
        lines = ignore_file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        limitations.append("Root .gitignore could not be read.")
        return None
    return PathSpec.from_lines("gitignore", lines)


def _safe_relative_path(root: Path, relative: str) -> Path | None:
    relative_path = Path(relative)
    if (
        relative_path.is_absolute()
        or ".." in relative_path.parts
        or any(part in IGNORED_DIRECTORIES for part in relative_path.parts)
        or any(part.startswith(".") for part in relative_path.parts[:-1])
        or relative_path.name.startswith(".env")
    ):
        return None
    path = root / relative_path
    if not path.resolve().is_relative_to(root):
        return None
    if any(
        parent.is_symlink()
        for parent in (path, *path.parents)
        if parent != root and parent.is_relative_to(root)
    ):
        return None
    return path if path.is_file() else None


def _walk_files(root: Path, ignore_spec: PathSpec | None):
    for current, directories, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        current_relative = current_path.relative_to(root).as_posix()
        directories[:] = sorted(
            name for name in directories
            if name not in IGNORED_DIRECTORIES
            and not name.startswith(".")
            and not (current_path / name).is_symlink()
            and not (
                ignore_spec
                and ignore_spec.match_file(
                    f"{name}/" if current_relative == "." else f"{current_relative}/{name}/"
                )
            )
        )
        for name in sorted(filenames):
            relative = (current_path / name).relative_to(root).as_posix()
            if ignore_spec and ignore_spec.match_file(relative):
                continue
            yield relative


def _read_text(path: Path, max_file_bytes: int) -> tuple[str | None, str | None]:
    try:
        if path.stat().st_size > max_file_bytes:
            return None, "large"
        content = path.read_bytes()
    except OSError:
        logger.warning("Skipping inaccessible repository file")
        return None, "inaccessible"
    if b"\x00" in content:
        return None, "binary"
    try:
        return content.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "binary"


def _detect_framework(package: dict) -> tuple[Literal["react", "vue", "mixed", "unknown"], str | None]:
    dependencies = {}
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        entries = package.get(section, {})
        if isinstance(entries, dict):
            dependencies.update(entries)
    has_react = "react" in dependencies
    has_vue = "vue" in dependencies
    framework: Literal["react", "vue", "mixed", "unknown"] = (
        "mixed" if has_react and has_vue
        else "react" if has_react
        else "vue" if has_vue
        else "unknown"
    )
    version = None
    if has_vue:
        raw_version = str(dependencies["vue"])
        version = "2" if raw_version.startswith("2") or "2." in raw_version else "3"
    return framework, version


def _directory_structure(paths: list[str]) -> dict[str, list[str]]:
    entries: dict[str, set[str]] = {}
    for relative in paths:
        path = Path(relative)
        parent = path.parent.as_posix()
        parent = "." if parent == "." else parent
        entries.setdefault(parent, set()).add(path.name)
    return {
        directory: sorted(names)[:50]
        for directory, names in sorted(entries.items())[:75]
    }


def scan_repository(
    repository_path: Path, max_scan_files: int = 5000, max_file_bytes: int = 512_000
) -> ScannedRepository:
    root = validate_source_folder(repository_path)
    limitations = []
    git_files = _git_file_list(root)
    if git_files is None:
        ignore_spec = _root_ignore_spec(root, limitations)
        if (root / ".gitignore").exists():
            limitations.append(
                "Only root .gitignore patterns are applied for non-Git folders."
            )
        paths = _walk_files(root, ignore_spec)
    else:
        paths = iter(git_files)

    source_documents = []
    config_paths = []
    discovered_paths = []
    scanned_sources = files_skipped_large = files_skipped_binary = 0
    files_scanned = total_config_files = 0
    config_limit_reached = False
    scan_limit_reached = False
    package_info = {}
    skipped_files: list[SkippedFile] = []
    for relative in paths:
        if not relative:
            continue
        source_file = Path(relative).suffix.lower() in SOURCE_EXTENSIONS
        config_file = _is_config(Path(relative).name)
        if not source_file and not config_file:
            continue
        safe_path = _safe_relative_path(root, relative)
        if safe_path is None:
            continue
        if config_file:
            total_config_files += 1
            if (
                relative != "package.json"
                and len(config_paths) >= MAX_CONFIG_FILES
            ):
                if not config_limit_reached:
                    limitations.append(
                        f"Config file inventory stopped at the {MAX_CONFIG_FILES}-file limit."
                    )
                    config_limit_reached = True
                continue
            config_paths.append(relative)
            discovered_paths.append(relative)
            files_scanned += 1
            if relative != "package.json":
                continue
        if source_file:
            if scanned_sources >= max_scan_files:
                scan_limit_reached = True
                break
            scanned_sources += 1
        content, skipped_reason = _read_text(safe_path, max_file_bytes)
        if skipped_reason == "large":
            files_skipped_large += 1
            discovered_paths.append(relative)
            skipped_files.append(SkippedFile(file_path=relative, reason="file exceeds size limit"))
            continue
        if skipped_reason == "binary":
            files_skipped_binary += 1
            skipped_files.append(SkippedFile(file_path=relative, reason="binary or non-UTF-8 content"))
            continue
        if content is None:
            skipped_files.append(SkippedFile(file_path=relative, reason="file is inaccessible"))
            continue
        if source_file:
            files_scanned += 1
            discovered_paths.append(relative)
            source_documents.append(SourceDocument(relative, content))
        if config_file and relative == "package.json":
            try:
                value = json.loads(content)
                if isinstance(value, dict):
                    package_info = value
            except json.JSONDecodeError:
                limitations.append("package.json is invalid; framework detection is uncertain.")

    if scan_limit_reached:
        limitations.append(f"Source scan stopped at the {max_scan_files}-file limit.")
    if not package_info:
        limitations.append("No valid root package.json; framework detection may be incomplete.")
    framework, vue_version = _detect_framework(package_info)
    languages = sorted({
        {".js": "javascript", ".jsx": "javascript", ".ts": "typescript",
         ".tsx": "typescript", ".vue": "vue"}[Path(doc.file_path).suffix.lower()]
        for doc in source_documents
    })
    source_paths = [doc.file_path for doc in source_documents]
    config_paths.sort()
    metadata = RepositoryScan(
        repository_path=str(root),
        framework=framework,
        vue_version=vue_version,
        languages=languages,
        source_files=source_paths[:500],
        config_files=config_paths[:100],
        directory_structure=_directory_structure(discovered_paths),
        statistics=RepositoryStatistics(
            files_discovered=scanned_sources,
            files_scanned=files_scanned,
            source_files=len(source_documents),
            files_parsed=0,
            config_files=total_config_files,
            files_skipped_large=files_skipped_large,
            files_skipped_binary=files_skipped_binary,
            parse_errors=0,
        ),
        limitations=limitations,
        skipped_files=skipped_files,
    )
    return ScannedRepository(metadata, source_documents)
