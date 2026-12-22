import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agents.bug_agent import enrich_bug_analysis_report, run_bug_analysis
from app.api import bug_routes
from app.config import Settings
from app.errors import ProviderError
from app.main import app
from app.schemas.bug_report import BugAnalysisReport, VideoAnalysis, VideoObservation
from app.schemas.code_intelligence import BugAnalysisReportV2
from app.schemas.fix_plan import FixPlan


def _commit_test_repository(repository):
    subprocess.run(
        ["git", "-C", str(repository), "config", "user.name", "API Test"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repository), "config", "user.email", "api-test@example.invalid"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repository), "add", "."],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repository), "commit", "-m", "initial test source"],
        check=True,
        capture_output=True,
    )


class StubLLM:
    """Deterministic transport stub; this does not perform AI analysis."""

    def __init__(self):
        self.calls = []
        self.video = None

    def generate(self, prompt, output_schema, frames):
        self.calls.append((prompt, output_schema, frames))
        if output_schema is VideoAnalysis:
            self.video = {
                "observations": [{"timestamp": frames[0].timestamp, "observation": "Synthetic test pattern."}],
                "reproduction_steps": [],
                "search_terms": ["checkout"],
                "limitations": ["Synthetic fixture, not a real bug recording."],
            }
            return output_schema.model_validate(self.video)
        context = json.loads(
            prompt.rsplit("\n", 1)[1]
            if "bounded repository context below" in prompt
            else prompt.split("\n", 1)[1]
        )
        if "search_results" in context:
            source = context["search_results"][0]
            source_path = source["file_path"]
            source_start = source["location"]["start_line"]
            source_end = source["location"]["end_line"]
            source_content = source["snippet"]
            framework = context["repository"]["framework"]
        else:
            source = context["repository"]["files"][0]
            source_path = source["path"]
            source_start = source["start_line"]
            source_end = source["end_line"]
            source_content = source["content"].rstrip("\n")
            framework = context["repository"]["framework"]
        return output_schema.model_validate({
            "bug_summary": "Stubbed checkout report",
            "reproduction_steps": ["User reports checking out a cart."],
            "expected_behavior": "Ticket reports a current total.",
            "actual_behavior": "Cannot establish from the synthetic recording.",
            "framework": framework,
            "relevant_files": [{
                "file_path": source_path, "reason": "Contains checkout",
                "start_line": source_start, "end_line": source_end,
                "relevant_code": source_content,
            }],
            "root_cause_hypotheses": [{
                "description": "Cart total may be stale; requires runtime verification.",
                "evidence": [f"{source_path}:2 returns cart.total"],
                "confidence": 0.3,
            }],
            "suggested_solutions": ["Verify total updates before proposing a fix."],
            "recommended_test_cases": ["Change quantity then assert checkout total."],
            "unresolved_questions": ["Does cart.total change with quantity?"],
            "overall_confidence": 0.2,
            "video_observations": self.video["observations"],
            "analysis_limitations": [],
        })


def _stub_proposal_planner(tmp_path):
    class Git:
        def validate_repository(self, repo_path):
            return Path(repo_path).resolve()

        def get_worktree_status(self, repo_path):
            return ""

    class Worktrees:
        def __init__(self):
            self.git = Git()
            self.repository = None

        def create_worktree(self, bug_id, repo_path, base_ref="HEAD"):
            self.repository = str(Path(repo_path).resolve())
            return {
                "bug_id": bug_id,
                "repository": self.repository,
                "branch_name": f"fix/{bug_id}",
                "worktree_path": str(tmp_path / "worktrees" / bug_id),
                "base_commit": "a" * 40,
                "status": "created",
            }

        def cleanup_worktree(self, repo_path, worktree_path):
            return {"worktree_path": str(worktree_path), "status": "removed"}

    class Planner:
        def __init__(self):
            self.worktrees = Worktrees()

        def create_fix_plan(self, bug_id, worktree_path, report):
            self.report = report
            plan = FixPlan.model_validate({
                "root_cause_verification": {
                    "status": "supported",
                    "confidence_level": "high",
                    "explanation": "The report identifies a state update gap.",
                    "evidence_ids": [],
                    "uncertainties": [],
                },
                "evidence": [],
                "files_to_modify": [],
                "implementation_strategy": [
                    "Confirm the premium formula before implementation."
                ],
                "risk_level": "medium",
                "regression_risks": [{
                    "risk": "An assumed formula could calculate the wrong premium.",
                    "likelihood": "medium",
                    "mitigation": "Use a confirmed business rule.",
                    "evidence_ids": [],
                }],
                "test_requirements": [{
                    "scenario": "Submit a changed amount using the confirmed rule.",
                    "test_type": "regression",
                    "expected_result": "The premium matches the confirmed calculation.",
                    "evidence_ids": [],
                }],
                "acceptance_criteria": [
                    "Premium updates using the confirmed calculation rule."
                ],
                "complexity": "low",
                "complexity_rationale": "The proposed change is localized.",
                "uncertainties": ["The premium formula is not confirmed."],
                "analysis_limitations": [],
                "business_rule_validation": {
                    "status": "needs_input",
                    "required": True,
                    "rule": None,
                    "source": "report",
                    "reviewer": None,
                    "test_only": False,
                    "clarification_question": "What is the approved premium formula?",
                },
                "plan_id": "stub-plan",
                "plan_version": 1,
                "workflow_id": None,
                "bug_id": bug_id,
                "status": "needs_input",
                "requires_human_approval": True,
                "repository": self.worktrees.repository,
                "worktree_path": str(worktree_path),
                "branch_name": f"fix/{bug_id}",
                "source_commit": "a" * 40,
                "root_cause_report_sha256": "b" * 64,
                "generated_at": datetime.now(timezone.utc),
            })
            return plan, tmp_path / "plan-v001.json"

    return Planner()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(bug_routes.settings, "workspace_dir", tmp_path / "workspace")
    monkeypatch.setattr(
        bug_routes.settings, "worktree_root", tmp_path / "managed-worktrees"
    )
    stub = StubLLM()
    app.dependency_overrides[bug_routes.get_llm] = lambda: stub
    with TestClient(app) as client:
        yield client, stub
    app.dependency_overrides.clear()


def test_real_media_git_and_multipart_workflow(client, repository, mp4):
    client, stub = client
    app.dependency_overrides[bug_routes.get_fix_planning_agent] = (
        lambda: _stub_proposal_planner(repository.parent)
    )
    original = (repository / "Cart.tsx").read_bytes()
    try:
        response = client.post(
            "/api/bugs/analyze",
            data={
                "title": "Display issue",
                "description": " ".join(f"noise{i}" for i in range(120)),
                "repo_path": str(repository),
            },
            files={"video": ("recording.mp4", mp4.read_bytes(), "video/mp4")},
        )
    finally:
        app.dependency_overrides.pop(bug_routes.get_fix_planning_agent, None)
    assert response.status_code == 200, response.text
    response_data = response.json()
    report = BugAnalysisReport.model_validate({
        key: response_data[key] for key in BugAnalysisReport.model_fields
    })
    assert report.relevant_files[0].file_path == "Cart.tsx"
    assert report.video_observations[0].timestamp == 0
    assert response_data["fix_plan"]["status"] == "needs_input"
    assert response_data["bug_id"]
    assert response_data["fix_plan_artifact_path"].endswith("plan-v001.json")
    assert len(stub.calls) == 2
    assert stub.calls[0][2]
    assert stub.calls[1][2] == []
    assert (repository / "Cart.tsx").read_bytes() == original
    assert list((bug_routes.settings.workspace_dir / "uploads").iterdir()) == []
    assert report.analysis_limitations


def test_local_source_folder_without_git_workflow(client, tmp_path, mp4):
    source = tmp_path / "source-only"
    source.mkdir()
    (source / "package.json").write_text('{"dependencies":{"react":"^19"}}')
    (source / "Cart.tsx").write_text(
        "export function checkout(cart) {\n  return cart.total;\n}\n",
        encoding="utf-8",
    )
    client, stub = client
    response = client.post(
        "/api/bugs/analyze",
        data={"title": "Incorrect total", "description": "Total remains stale.", "repo_path": str(source)},
        files={"video": ("recording.mp4", mp4.read_bytes(), "video/mp4")},
    )
    assert response.status_code == 400, response.text
    assert "Git repository" in response.json()["detail"]
    assert len(stub.calls) == 0


def test_business_rule_reaches_analysis_prompt_report_and_planner(client, repository, mp4):
    client, stub = client
    planner = _stub_proposal_planner(repository.parent)
    app.dependency_overrides[bug_routes.get_fix_planning_agent] = lambda: planner
    rule = "Premium equals 10% of amount.\npremium = Number(amount) * 0.1"
    response = client.post(
        "/api/bugs/analyze",
        data={
            "title": "Premium is stale",
            "description": "Premium does not update.",
            "repo_path": str(repository),
            "business_rule": rule,
        },
        files={"video": ("recording.mp4", mp4.read_bytes(), "video/mp4")},
    )
    assert response.status_code == 200, response.text
    context = json.loads(stub.calls[1][0].split("\n", 1)[1])
    assert context["business_rule"] == rule
    assert "Keep unrelated, incomplete or conflicting requirements" in stub.calls[1][0]
    # StubLLM omits the field: the backend must still preserve the original input.
    assert response.json()["business_rule"] == rule
    assert planner.report.business_rule == rule
    assert BugAnalysisReport.model_validate_json(
        planner.report.model_dump_json()
    ).business_rule == rule
    assert response.json()["fix_plan"]["status"] == "needs_input"
    assert response.json()["code_changes"]["status"] == "not_applied"
    assert response.json()["test_report"] is None
    assert "stage=plan" in response.json()["human_review"]["next_step"]


def test_v2_analysis_adds_bounded_repository_intelligence(client, repository, mp4):
    client, stub = client
    response = client.post(
        "/api/v2/bugs/analyze",
        data={
            "title": "Checkout total stays stale",
            "description": "The premium total does not update after submit.",
            "repo_path": str(repository),
        },
        files={"video": ("recording.mp4", mp4.read_bytes(), "video/mp4")},
    )
    assert response.status_code == 200, response.text
    report = BugAnalysisReportV2.model_validate(response.json())
    intelligence = report.repository_intelligence
    assert intelligence.scan.framework == "react"
    assert intelligence.search_results[0].file_path == "Cart.tsx"
    assert intelligence.context_characters <= 30_000
    assert report.relevant_files[0].file_path == "Cart.tsx"
    assert len(stub.calls) == 3


def test_v1_analysis_response_adds_fix_plan(client, repository, mp4):
    client, _ = client
    app.dependency_overrides[bug_routes.get_fix_planning_agent] = (
        lambda: _stub_proposal_planner(repository.parent)
    )
    try:
        response = client.post(
            "/api/bugs/analyze",
            data={"title": "Bug", "description": "Details", "repo_path": str(repository)},
            files={"video": ("recording.mp4", mp4.read_bytes(), "video/mp4")},
        )
    finally:
        app.dependency_overrides.pop(bug_routes.get_fix_planning_agent, None)
    assert response.status_code == 200, response.text
    assert "bug_summary" in response.json()
    body = response.json()
    assert body["fix_plan"]["status"] == "needs_input"
    assert body["code_changes"]["status"] == "needs_input"
    assert body["code_changes"]["diff"] == ""
    assert body["test_report"] is None
    assert body["human_review"]["status"] == "needs_input"
    assert body["fix_summary"] and body["test_cases"]


@pytest.mark.parametrize("filename,data,status", [
    ("clip.mov", b"x", 400),
    ("clip.mp4", b"", 400),
    ("clip.mp4", b"corrupt", 400),
])
def test_bad_uploads(client, repository, filename, data, status):
    client, stub = client
    _commit_test_repository(repository)
    response = client.post(
        "/api/bugs/analyze",
        data={"title": "Bug", "description": "Details", "repo_path": str(repository)},
        files={"video": (filename, data)},
    )
    assert response.status_code == status
    assert stub.calls == []


def test_upload_limit_and_cleanup(client, repository, monkeypatch):
    monkeypatch.setattr(bug_routes, "MAX_VIDEO_SIZE", 3)
    client, _ = client
    _commit_test_repository(repository)
    response = client.post(
        "/api/bugs/analyze",
        data={"title": "Bug", "description": "Details", "repo_path": str(repository)},
        files={"video": ("clip.mp4", b"1234")},
    )
    assert response.status_code == 413
    assert list((bug_routes.settings.workspace_dir / "uploads").iterdir()) == []


def test_provider_failure_has_no_internal_details(client, repository, mp4):
    client, stub = client
    _commit_test_repository(repository)
    def fail(*args, **kwargs):
        raise ProviderError("LLM request failed")
    stub.generate = fail
    response = client.post(
        "/api/bugs/analyze",
        data={"title": "Bug", "description": "Details", "repo_path": str(repository)},
        files={"video": ("clip.mp4", mp4.read_bytes())},
    )
    assert response.status_code == 502
    assert list((bug_routes.settings.workspace_dir / "uploads").iterdir()) == []


@pytest.mark.parametrize("field,value", [
    ("file_path", "../Secret.ts"),
    ("start_line", 999),
    ("relevant_code", "invented code"),
])
def test_rejects_fabricated_code_evidence(repository, mp4, field, value):
    class InvalidLLM(StubLLM):
        def generate(self, prompt, output_schema, frames):
            result = super().generate(prompt, output_schema, frames)
            if output_schema is BugAnalysisReport:
                setattr(result.relevant_files[0], field, value)
            return result
    with pytest.raises(ProviderError, match="cited|citation"):
        run_bug_analysis("checkout", "stale total", mp4, repository, InvalidLLM(),
                         Settings(_env_file=None, max_video_frames=2))


def test_rejects_fabricated_video_evidence(repository, mp4):
    class InvalidLLM(StubLLM):
        def generate(self, prompt, output_schema, frames):
            result = super().generate(prompt, output_schema, frames)
            if output_schema is VideoAnalysis:
                result.observations[0].timestamp = 12345
            return result
    with pytest.raises(ProviderError, match="timestamp"):
        run_bug_analysis("checkout", "stale total", mp4, repository, InvalidLLM())

def test_enrichment_preserves_complete_original_video_observations(repository, mp4):
    stub = StubLLM()
    report = run_bug_analysis(
        "checkout", "stale total", mp4, repository, stub,
        Settings(_env_file=None, max_video_frames=2),
    )
    original_observations = [
        VideoObservation(timestamp=0, observation=f"Observation {index}: " + ("detail " * 60))
        for index in range(16)
    ]
    report.video_observations = original_observations

    enriched = enrich_bug_analysis_report(
        report, "checkout", "stale total", repository, llm=stub,
        config=Settings(_env_file=None, max_video_frames=2),
    )

    assert enriched.video_observations == original_observations



def test_verified_plan_waits_for_approval_without_modification_or_testing(
    client, repository, mp4, monkeypatch
):
    client, _stub = client
    planner = _stub_proposal_planner(repository.parent)
    original_create = planner.create_fix_plan

    def verified_plan(*args, **kwargs):
        plan, artifact = original_create(*args, **kwargs)
        plan.business_rule_validation.status = "verified"
        plan.business_rule_validation.rule = "Premium equals 10% of amount."
        plan.status = "awaiting_human_review"
        return plan, artifact

    monkeypatch.setattr(planner, "create_fix_plan", verified_plan)
    app.dependency_overrides[bug_routes.get_fix_planning_agent] = lambda: planner
    response = client.post(
        "/api/bugs/analyze",
        data={
            "title": "Premium is stale",
            "description": "Premium does not update.",
            "repo_path": str(repository),
            "business_rule": "Premium equals 10% of amount.",
        },
        files={"video": ("recording.mp4", mp4.read_bytes(), "video/mp4")},
    )
    app.dependency_overrides.pop(bug_routes.get_fix_planning_agent, None)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["fix_plan"]["status"] == "awaiting_human_review"
    assert body["code_changes"]["status"] == "not_applied"
    assert body["test_report"] is None
    assert body["human_review"]["status"] == "awaiting_plan_approval"
    assert "stage=plan" in body["human_review"]["next_step"]
