import json

from app.services.repository_scanner import scan_repository


def test_scanner_applies_limits_ignores_and_detects_framework(tmp_path):
    root = tmp_path / "source"
    (root / "src").mkdir(parents=True)
    (root / "build").mkdir()
    (root / "package.json").write_text(json.dumps({
        "dependencies": {"vue": "^2.7.0"},
    }))
    (root / ".gitignore").write_text("ignored.js\nbuild/\n")
    (root / ".eslintrc.json").write_text("{}")
    (root / "src" / "App.vue").write_text("<template><main /></template>")
    (root / "src" / "large.ts").write_text("x" * 140)
    (root / "src" / "binary.ts").write_bytes(b"const value = '\x00';")
    (root / "ignored.js").write_text("export const ignored = true")
    (root / "build" / "Generated.ts").write_text("export const generated = true")

    scan = scan_repository(root, max_scan_files=10, max_file_bytes=128)

    assert scan.metadata.framework == "vue"
    assert scan.metadata.vue_version == "2"
    assert [doc.file_path for doc in scan.source_documents] == ["src/App.vue"]
    assert scan.metadata.config_files == [".eslintrc.json", "package.json"]
    assert scan.metadata.statistics.files_skipped_large == 1
    assert scan.metadata.statistics.files_skipped_binary == 1
    skipped = {item.file_path: item.reason for item in scan.metadata.skipped_files}
    assert skipped["src/large.ts"] == "file exceeds size limit"
    assert skipped["src/binary.ts"] == "binary or non-UTF-8 content"
    assert any("root .gitignore" in item for item in scan.metadata.limitations)
