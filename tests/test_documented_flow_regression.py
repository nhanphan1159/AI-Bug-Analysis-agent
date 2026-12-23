"""Executable checks for the README's standalone M2 handoff and local demo."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from app.schemas.fix_plan import FixPlanRequest
from samples import demo


ROOT = Path(__file__).resolve().parents[1]


def test_readme_m2_jq_payload_accepts_proposal_response(tmp_path):
    if not shutil.which("jq"):
        pytest.skip("jq is required to execute the documented M2 command")

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    command = re.search(r"## M2:.*?```sh\n(.*?)\n```", readme, re.DOTALL)
    assert command, "README must include the standalone M2 shell command"
    jq_command = command.group(1).split(" |\ncurl", 1)[0]
    assert jq_command.startswith("REPORT=")

    analysis = {
        "business_rule": None,
        "bug_summary": "Checkout total stays stale",
        "reproduction_steps": ["Change quantity"],
        "expected_behavior": "Total updates",
        "actual_behavior": "Total is stale",
        "framework": "react",
        "relevant_files": [],
        "root_cause_hypotheses": [],
        "suggested_solutions": [],
        "recommended_test_cases": [],
        "unresolved_questions": [],
        "overall_confidence": 0.5,
        "video_observations": [],
        "analysis_limitations": [],
    }
    proposal = {
        **analysis,
        "bug_id": "checkout-123",
        "fix_plan": {"status": "needs_input"},
        "fix_plan_artifact_path": "/path/to/plan.json",
        "code_changes": {"status": "needs_input"},
        "test_report": None,
        "human_review": {"status": "needs_input"},
        "test_cases": [],
        "fix_summary": "Planning only",
    }
    report = tmp_path / "proposal.json"
    report.write_text(json.dumps(proposal), encoding="utf-8")
    jq_command = jq_command.replace("REPORT=/tmp/insurance-premium-phase1-report.json", f"REPORT={report}")
    result = subprocess.run(
        ["sh", "-c", jq_command], capture_output=True, text=True, check=True, timeout=10
    )
    payload = json.loads(result.stdout)
    validated = FixPlanRequest.model_validate(payload)
    assert validated.root_cause_report.model_dump(mode="json") == analysis
    assert validated.bug_id == "insurance-premium"
    assert validated.worktree_path == "/path/to/managed-worktrees/bug-demo-<id>/insurance-premium"


def test_demo_submits_plain_folder_to_analysis_only_route(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "plain-source"
    folder.mkdir()
    video = tmp_path / "recording.mp4"
    video.write_bytes(b"example video")
    request_details = {}

    def respond(request):
        request_details["url"] = str(request.url)
        request_details["body"] = request.content
        return httpx.Response(200, json={"bug_summary": "Analyzed"})

    transport = httpx.MockTransport(respond)

    def post(url, **kwargs):
        with httpx.Client(transport=transport) as client:
            return client.post(url, **kwargs)

    monkeypatch.setattr(demo.httpx, "post", post)
    monkeypatch.setattr(sys, "argv", [
        "demo", "--title", "Checkout", "--description", "Stale total",
        "--video", str(video), "--repo", str(folder),
    ])
    assert demo.main() == 0
    assert request_details["url"] == "http://127.0.0.1:8000/api/v2/bugs/analyze"
    assert str(folder).encode() in request_details["body"]
    assert json.loads(capsys.readouterr().out) == {"bug_summary": "Analyzed"}
