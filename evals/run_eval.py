#!/usr/bin/env python3
"""Evaluate bug-analysis artifacts against a small, explicitly curated manifest."""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError as exc:  # pragma: no cover - environment dependent
    raise SystemExit("Install PyYAML to run evals: pip install pyyaml") from exc


def citation_valid(citation: dict[str, Any], repo: Path) -> bool:
    path = citation.get("file_path") or citation.get("path")
    start = citation.get("start_line")
    end = citation.get("end_line")
    if not isinstance(path, str) or not isinstance(start, int) or not isinstance(end, int):
        return False
    target = (repo / path).resolve()
    try:
        target.relative_to(repo.resolve())
    except ValueError:
        return False
    if not target.is_file() or start < 1 or end < start:
        return False
    return end <= len(target.read_text(encoding="utf-8", errors="replace").splitlines())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, default=Path("evals/manifest.yaml"))
    parser.add_argument("--reports-dir", type=Path, default=Path("workspace/workflow-reports"))
    parser.add_argument("--output", type=Path, default=Path("evals/results.json"))
    args = parser.parse_args()
    manifest = yaml.safe_load(args.manifest.read_text(encoding="utf-8")) or {}
    results = []
    for case in manifest.get("cases", []):
        started = time.monotonic()
        row = {"id": case.get("id"), "status": "missing_report"}
        try:
            report_path = args.reports_dir / str(case["id"]) / "root-cause.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))
            repo = Path(case["repository_path"]).resolve()
            ranked = [
                item.get("file_path") for item in report.get("relevant_files", [])
                if isinstance(item, dict)
            ][:3]
            expected = set(case.get("correct_files", []))
            row.update({
                "status": "evaluated",
                "top3_file_accuracy": bool(expected.intersection(ranked)),
                "citation_validity": all(
                    citation_valid(item, repo)
                    for item in report.get("relevant_files", [])
                    if isinstance(item, dict)
                ),
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "llm_call_count": report.get("llm_call_count"),
            })
        except Exception as exc:
            row.update({"status": "error", "error": type(exc).__name__})
        results.append(row)
        print(json.dumps(row, ensure_ascii=False))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
