import subprocess

import pytest
from app.services.repository_service import analyze_repository


def test_targeted_excerpts_find_late_matches_and_preserve_lines(repository):
    source = "// filler\n" * 300 + "  export const checkout = cart.total;\n"
    (repository / "Late.ts").write_text(source)
    (repository / "noise.ts").write_text("export const unrelated = true;")
    (repository / "node_modules").mkdir()
    (repository / "node_modules" / "bad.ts").write_text("checkout secret")
    context = analyze_repository(repository, "checkout", max_chars=256)
    assert context.framework == "react"
    assert {file.path for file in context.files} == {"Cart.tsx", "Late.ts"}
    late = next(file for file in context.files if file.path == "Late.ts")
    assert late.start_line > 1
    assert "  export const checkout" in late.content
    assert len(late.content) <= 256
    assert late.content.splitlines()[-1] == source.splitlines()[late.end_line - 1]


def test_never_reads_symlinks_or_ignored_files(repository, tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (external / "Secret.ts").write_text("checkout private secret")
    (repository / "Linked.ts").symlink_to(external / "Secret.ts")
    (repository / "linked").symlink_to(external, target_is_directory=True)
    (repository / ".gitignore").write_text("Ignored.ts\n")
    (repository / "Ignored.ts").write_text("checkout secret")
    result = analyze_repository(repository, "checkout")
    assert [file.path for file in result.files] == ["Cart.tsx"]


def test_scan_and_context_limits_are_explicit(repository):
    (repository / "A.ts").write_text("checkout " * 100)
    result = analyze_repository(
        repository, "checkout", max_files=1, max_scan_files=1, max_file_bytes=100,
    )
    assert result.files == []
    assert any("scan limit" in message for message in result.limitations)
    assert any("No matching" in message for message in result.limitations)


def test_invalid_manifest_is_reported(repository):
    (repository / "package.json").write_text("bad json")
    result = analyze_repository(repository, "checkout")
    assert result.framework == "unknown"
    assert any("invalid" in item for item in result.limitations)


def test_local_source_folder_without_git_is_supported(tmp_path):
    (tmp_path / "package.json").write_text('{"dependencies":{"vue":"^3"}}')
    (tmp_path / "Cart.vue").write_text("<template>{{ checkout.total }}</template>")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "Secret.ts").write_text("checkout private secret")
    result = analyze_repository(tmp_path, "checkout")
    assert result.framework == "vue"
    assert [file.path for file in result.files] == ["Cart.vue"]
    assert any("not a Git repository" in item for item in result.limitations)


def test_repository_config_cannot_launch_filesystem_monitor(repository, tmp_path):
    marker = tmp_path / "monitor-ran"
    monitor = tmp_path / "monitor.sh"
    monitor.write_text(f"#!/bin/sh\nprintf invoked > '{marker}'\n")
    monitor.chmod(0o700)
    subprocess.run(
        ["git", "-C", str(repository), "config", "core.fsmonitor", str(monitor)],
        check=True, capture_output=True,
    )
    assert analyze_repository(repository, "checkout").files
    assert not marker.exists()
