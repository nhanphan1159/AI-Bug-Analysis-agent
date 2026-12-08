import json

import pytest
from fastapi.testclient import TestClient

from app.agents.bug_agent import run_bug_analysis
from app.api import bug_routes
from app.config import Settings
from app.errors import ProviderError
from app.main import app
from app.schemas.bug_report import BugAnalysisReport, VideoAnalysis
from app.schemas.code_intelligence import BugAnalysisReportV2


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


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(bug_routes.settings, "workspace_dir", tmp_path / "workspace")
    stub = StubLLM()
    app.dependency_overrides[bug_routes.get_llm] = lambda: stub
    with TestClient(app) as client:
        yield client, stub
    app.dependency_overrides.clear()


def test_real_media_git_and_multipart_workflow(client, repository, mp4):
    client, stub = client
    original = (repository / "Cart.tsx").read_bytes()
    response = client.post(
        "/api/bugs/analyze",
        data={
            "title": "Display issue",
            "description": " ".join(f"noise{i}" for i in range(120)),
            "repo_path": str(repository),
        },
        files={"video": ("recording.mp4", mp4.read_bytes(), "video/mp4")},
    )
    assert response.status_code == 200, response.text
    report = BugAnalysisReport.model_validate(response.json())
    assert report.relevant_files[0].file_path == "Cart.tsx"
    assert report.video_observations[0].timestamp == 0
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
    assert response.status_code == 200, response.text
    assert response.json()["relevant_files"][0]["file_path"] == "Cart.tsx"
    assert any("not a Git repository" in item for item in response.json()["analysis_limitations"])
    assert len(stub.calls) == 2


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


def test_v1_response_shape_remains_unchanged(client, repository, mp4):
    client, _ = client
    response = client.post(
        "/api/bugs/analyze",
        data={"title": "Bug", "description": "Details", "repo_path": str(repository)},
        files={"video": ("recording.mp4", mp4.read_bytes(), "video/mp4")},
    )
    assert response.status_code == 200, response.text
    assert "repository_intelligence" not in response.json()


@pytest.mark.parametrize("filename,data,status", [
    ("clip.mov", b"x", 400),
    ("clip.mp4", b"", 400),
    ("clip.mp4", b"corrupt", 400),
])
def test_bad_uploads(client, repository, filename, data, status):
    client, stub = client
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
    response = client.post(
        "/api/bugs/analyze",
        data={"title": "Bug", "description": "Details", "repo_path": str(repository)},
        files={"video": ("clip.mp4", b"1234")},
    )
    assert response.status_code == 413
    assert list((bug_routes.settings.workspace_dir / "uploads").iterdir()) == []


def test_provider_failure_has_no_internal_details(client, repository, mp4):
    client, stub = client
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
