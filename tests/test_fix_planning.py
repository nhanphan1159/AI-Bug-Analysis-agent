import hashlib
import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app.agents.fix_planning_agent import FixPlanningAgent, FixPlanInputError
from app.api import fix_plan_routes
from app.config import Settings
from app.errors import ProviderError
from app.schemas.bug_report import BugAnalysisReport
from app.schemas.code_intelligence import BugAnalysisReportV2
from app.schemas.fix_plan import FixPlanContent, RootCauseReportSnapshot
from app.schemas.phase3 import BusinessRuleInputRequest
from app.main import app
from app.services.fix_artifact_store import FixArtifactStore
from app.services.fix_plan_workflow import FixPlanWorkflowService
from app.services.worktree_service import WorktreeService


SOURCE = (
    'import { useState } from "react";\n'
    "export default function App() {\n"
    "  const [amount, setAmount] = useState(1000);\n"
    "  const [premium, setPremium] = useState(100);\n"
    "  const handleSubmit = () => {\n"
    "    setAmount(Number(amount) + 100);\n"
    "  };\n"
    "  return <p>{premium}</p>;\n"
    "}\n"
)


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()


def _v2_report(report: BugAnalysisReport, repository: Path) -> BugAnalysisReportV2:
    return BugAnalysisReportV2.model_validate({
        **report.model_dump(mode="json"),
        "repository_intelligence": {
            "scan": {
                "repository_path": str(repository),
                "framework": "react",
                "languages": ["javascript"],
                "source_files": ["App.jsx"],
                "config_files": [],
                "directory_structure": {".": ["App.jsx"]},
                "statistics": {
                    "files_discovered": 1,
                    "files_scanned": 1,
                    "source_files": 1,
                    "config_files": 0,
                    "files_skipped_large": 0,
                    "files_skipped_binary": 0,
                    "parse_errors": 0,
                },
                "limitations": ["Phase 2 evidence marker"],
            },
            "symbols": [],
            "component_dependencies": [],
            "api_flows": [],
            "state_findings": [],
            "search_results": [],
            "context_characters": 0,
            "limitations": [],
        },
    })


@pytest.fixture
def planning_context(tmp_path):
    repository = tmp_path / "source-repo"
    repository.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repository)],
        check=True,
        capture_output=True,
    )
    _git(repository, "config", "user.name", "Fix Plan Test")
    _git(repository, "config", "user.email", "fix-plan-test@example.invalid")
    (repository / "App.jsx").write_text(SOURCE, encoding="utf-8")
    _git(repository, "add", "App.jsx")
    _git(repository, "commit", "-m", "initial")

    manager = WorktreeService(tmp_path / "managed-worktrees")
    worktree_result = manager.create_worktree("insurance-premium", repository)
    worktree = Path(worktree_result["worktree_path"])
    report = BugAnalysisReport.model_validate({
        "bug_summary": "Premium display does not update after submission.",
        "reproduction_steps": ["Submit the calculator form."],
        "expected_behavior": "Premium reflects the submitted amount.",
        "actual_behavior": "The amount changes while the displayed premium remains unchanged.",
        "framework": "react",
        "relevant_files": [{
            "file_path": "App.jsx",
            "reason": "The submit handler changes amount and renders premium.",
            "start_line": 3,
            "end_line": 8,
            "relevant_code": "\n".join(SOURCE.splitlines()[2:8]),
        }],
        "root_cause_hypotheses": [{
            "description": "The submit handler updates amount but not premium.",
            "evidence": ["App.jsx:4-8"],
            "confidence": 0.8,
        }],
        "suggested_solutions": ["Review how premium should be recalculated."],
        "recommended_test_cases": ["Submit a changed amount and verify premium."],
        "unresolved_questions": ["What approved business rule calculates premium?"],
        "overall_confidence": 0.7,
        "video_observations": [{"timestamp": 0, "observation": "Calculator is displayed."}],
        "analysis_limitations": [],
    })
    config = Settings(
        _env_file=None,
        workspace_dir=tmp_path / "workspace",
        worktree_root=tmp_path / "managed-worktrees",
    )
    return repository, worktree, report, manager, config


class StubPlanningLLM:
    def __init__(
        self,
        invalid_code=False,
        root_cause_status="supported",
        confidence_level="high",
    ):
        self.prompts = []
        self.invalid_code = invalid_code
        self.root_cause_status = root_cause_status
        self.confidence_level = confidence_level

    def generate(self, prompt, output_schema, frames):
        assert output_schema is FixPlanContent
        assert frames == []
        assert "setAmount(Number(amount) + 100)" in prompt
        assert '"root_cause_report"' in prompt
        self.prompts.append(prompt)
        code = "\n".join(SOURCE.splitlines()[3:6])
        if self.invalid_code:
            code = "invented source code"
        confidently_supported = (
            self.root_cause_status == "supported"
            and self.confidence_level == "high"
        )
        return output_schema.model_validate({
            "root_cause_verification": {
                "status": self.root_cause_status,
                "confidence_level": self.confidence_level,
                "explanation": "The handler updates amount but has no premium update.",
                "evidence_ids": ["ev-premium"] if confidently_supported else [],
                "uncertainties": ["The intended premium formula is not provided."],
            },
            "evidence": [{
                "evidence_id": "ev-premium",
                "file_path": "App.jsx",
                "start_line": 4,
                "end_line": 6,
                "statement": "Premium is initialized separately while submit updates amount.",
                "code": code,
            }],
            "files_to_modify": [{
                "file_path": "App.jsx",
                "start_line": 4,
                "end_line": 6,
                "reason": "The submit handler owns the displayed amount and premium state.",
                "proposed_changes": [
                    "Update premium according to a separately approved business rule."
                ],
                "evidence_ids": ["ev-premium"],
            }] if confidently_supported else [],
            "implementation_strategy": [
                "Confirm the premium calculation rule before implementation."
            ],
            "risk_level": "medium",
            "regression_risks": [{
                "risk": "An assumed formula could produce incorrect premiums.",
                "likelihood": "medium",
                "mitigation": "Use a product-approved rule and cover its boundaries.",
                "evidence_ids": ["ev-premium"],
            }],
            "test_requirements": [{
                "scenario": "Submit a changed amount using the approved calculation rule.",
                "test_type": "regression",
                "expected_result": "The displayed premium matches the approved result.",
                "evidence_ids": ["ev-premium"],
            }],
            "acceptance_criteria": [
                "Premium updates after submission using an approved calculation rule."
            ],
            "complexity": "low",
            "complexity_rationale": "The observed behavior is localized to one component.",
            "uncertainties": ["The premium formula requires product confirmation."],
            "analysis_limitations": [],
        })


def test_fix_plan_is_evidence_checked_and_saved_outside_worktree(planning_context):
    _, worktree, report, manager, config = planning_context
    before = (worktree / "App.jsx").read_bytes()
    llm = StubPlanningLLM()
    agent = FixPlanningAgent(config, llm, manager)

    plan, artifact_path = agent.create_fix_plan(
        "insurance-premium", worktree, report
    )

    saved = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert plan.status == "needs_input"
    assert plan.root_cause_verification.status == "supported"
    assert plan.files_to_modify[0].file_path == "App.jsx"
    assert plan.root_cause_report_sha256
    assert plan.requires_human_approval is True
    assert plan.plan_id
    assert plan.plan_version == 1
    assert artifact_path == (
        config.workspace_dir
        / "fix-plans"
        / "insurance-premium"
        / "plan-v001.json"
    )
    assert not artifact_path.is_relative_to(worktree)
    assert saved["bug_id"] == "insurance-premium"
    assert saved["source_commit"] == _git(worktree, "rev-parse", "HEAD")
    assert (worktree / "App.jsx").read_bytes() == before
    assert _git(worktree, "status", "--porcelain") == ""


def test_fix_planning_rejects_stale_report_citations(planning_context):
    _, worktree, report, manager, config = planning_context
    report.relevant_files[0].relevant_code = "stale source"
    llm = StubPlanningLLM()

    with pytest.raises(FixPlanInputError, match="citations do not match"):
        FixPlanningAgent(config, llm, manager).create_fix_plan(
            "insurance-premium", worktree, report
        )

    assert llm.prompts == []
    assert not (config.workspace_dir / "fix-plans").exists()


def test_fix_planning_rejects_model_evidence_not_in_worktree(planning_context):
    _, worktree, report, manager, config = planning_context

    with pytest.raises(ProviderError, match="does not match"):
        FixPlanningAgent(
            config, StubPlanningLLM(invalid_code=True), manager
        ).create_fix_plan("insurance-premium", worktree, report)

    assert not (config.workspace_dir / "fix-plans").exists()


def test_fix_planning_marks_uncertain_cause_needs_review(planning_context):
    _, worktree, report, manager, config = planning_context
    plan, _ = FixPlanningAgent(
        config,
        StubPlanningLLM(root_cause_status="unverified", confidence_level="low"),
        manager,
    ).create_fix_plan("insurance-premium", worktree, report)

    assert plan.status == "needs_review"
    assert plan.requires_human_approval is True
    assert plan.files_to_modify == []


@pytest.mark.parametrize("report_version", ["v1", "v2"])
def test_fix_plan_api_accepts_root_cause_report(planning_context, report_version):
    repository, worktree, report, manager, config = planning_context
    agent = FixPlanningAgent(config, StubPlanningLLM(), manager)
    if report_version == "v2":
        report = _v2_report(report, repository)
    app.dependency_overrides[fix_plan_routes.get_fix_planning_agent] = lambda: agent
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/fixes/plans",
                json={
                    "bug_id": "insurance-premium",
                    "worktree_path": str(worktree),
                    "root_cause_report": report.model_dump(mode="json"),
                },
            )
    finally:
        app.dependency_overrides.pop(fix_plan_routes.get_fix_planning_agent, None)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["bug_id"] == "insurance-premium"
    assert body["status"] == "success"
    assert body["fix_plan"]["bug_id"] == "insurance-premium"
    assert body["fix_plan"]["status"] == "needs_input"
    assert body["fix_plan"]["requires_human_approval"] is True
    assert body["artifact_path"].endswith(
        "fix-plans/insurance-premium/plan-v001.json"
    )


def test_fix_planning_agent_consumes_v2_report(planning_context):
    _, worktree, report, manager, config = planning_context
    v2_report = _v2_report(report, worktree)
    llm = StubPlanningLLM()
    plan, _ = FixPlanningAgent(config, llm, manager).create_fix_plan(
        "insurance-premium", worktree, v2_report
    )

    assert plan.root_cause_verification.status == "supported"
    assert plan.files_to_modify[0].file_path == "App.jsx"
    assert "Phase 2 evidence marker" in llm.prompts[0]


def test_fix_plans_are_versioned_without_overwriting(planning_context):
    _, worktree, report, manager, config = planning_context
    agent = FixPlanningAgent(config, StubPlanningLLM(), manager)

    first, first_path = agent.create_fix_plan(
        "insurance-premium", worktree, report
    )
    second, second_path = agent.create_fix_plan(
        "insurance-premium", worktree, report
    )

    assert first.plan_version == 1
    assert second.plan_version == 2
    assert first.plan_id != second.plan_id
    assert first_path.is_file()
    assert second_path.is_file()


def test_human_business_rule_creates_approved_input_version(planning_context):
    _, worktree, report, manager, config = planning_context
    initial, _ = FixPlanningAgent(
        config, StubPlanningLLM(), manager
    ).create_fix_plan("insurance-premium", worktree, report)

    revised = FixPlanWorkflowService(config, manager).provide_business_rule(
        "insurance-premium",
        initial.plan_id,
        BusinessRuleInputRequest(
            rule="TEST ONLY: premium equals 10% of the submitted amount.",
            reviewer="workflow-test",
            test_only=True,
        ),
    )

    assert revised.plan_version == 2
    assert revised.plan_id != initial.plan_id
    assert revised.status == "awaiting_human_review"
    assert revised.business_rule_validation.status == "verified"
    assert revised.business_rule_validation.test_only is True
    assert revised.business_rule_validation.source == "test_fixture"
    assert "not an official requirement" in revised.uncertainties[-1]
    assert (worktree / "App.jsx").read_text(encoding="utf-8") == SOURCE


def test_fix_planning_adapts_the_supplied_root_cause_snapshot(planning_context):
    repository, worktree, _, manager, config = planning_context
    metadata = manager.inspect_managed_worktree_by_path(
        worktree, "insurance-premium"
    )
    lines = SOURCE.splitlines()
    snapshot = RootCauseReportSnapshot.model_validate({
        "root_cause_verification": {
            "status": "supported",
            "confidence_level": "medium",
            "explanation": "Submit updates amount but leaves premium unchanged.",
            "evidence_ids": ["source-3"],
            "uncertainties": [
                "The premium formula requires business clarification."
            ],
        },
        "evidence": [{
            "evidence_id": "source-3",
            "file_path": "App.jsx",
            "start_line": 6,
            "end_line": 6,
            "statement": "handleSubmit changes only amount.",
            "code": lines[5],
        }],
        "files_to_modify": [{
            "file_path": "App.jsx",
            "start_line": 6,
            "end_line": 8,
            "reason": "The submit handler does not update premium.",
            "proposed_changes": ["Use the confirmed premium rule."],
            "evidence_ids": ["source-3"],
        }],
        "implementation_strategy": [
            "Wait for the premium formula before implementation."
        ],
        "risk_level": "medium",
        "regression_risks": [{
            "risk": "An invented formula could produce an incorrect premium.",
            "likelihood": "high",
            "mitigation": "Require product clarification.",
            "evidence_ids": ["source-3"],
        }],
        "test_requirements": [{
            "scenario": "Submit a changed amount.",
            "test_type": "regression",
            "expected_result": "Premium follows the confirmed formula.",
            "evidence_ids": ["source-3"],
        }],
        "acceptance_criteria": ["Premium follows the confirmed formula."],
        "complexity": "low",
        "complexity_rationale": "One handler is in scope.",
        "uncertainties": [
            "The exact premium calculation formula is unknown."
        ],
        "analysis_limitations": ["Static analysis only."],
        "bug_id": "insurance-premium",
        "status": "needs_review",
        "requires_human_approval": True,
        "repository": metadata["repository"],
        "worktree_path": metadata["worktree_path"],
        "branch_name": metadata["branch_name"],
        "source_commit": metadata["base_commit"],
        "root_cause_report_sha256": "a" * 64,
        "generated_at": "2026-12-09T02:42:21.282019Z",
    })

    plan, _ = FixPlanningAgent(
        config, StubPlanningLLM(), manager
    ).create_fix_plan("insurance-premium", worktree, snapshot)

    assert plan.status == "needs_input"
    assert plan.business_rule_validation.status == "needs_input"
    assert "premium formula" in plan.business_rule_validation.clarification_question
    canonical_input = json.dumps(
        snapshot.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    assert plan.root_cause_report_sha256 == hashlib.sha256(
        canonical_input.encode("utf-8")
    ).hexdigest()


@pytest.mark.parametrize(
    "update",
    [
        {"remove_worktree_path": True},
        {"root_cause_report": {"bug_summary": "Incomplete report"}},
        {"bug_id": "../invalid"},
    ],
    ids=["missing-worktree-path", "invalid-report", "invalid-bug-id"],
)
def test_fix_plan_api_validation_errors(planning_context, update):
    _, worktree, report, manager, config = planning_context
    agent = FixPlanningAgent(config, StubPlanningLLM(), manager)
    app.dependency_overrides[fix_plan_routes.get_fix_planning_agent] = lambda: agent
    payload = {
        "bug_id": "insurance-premium",
        "worktree_path": str(worktree),
        "root_cause_report": report.model_dump(mode="json"),
    }
    if "remove_worktree_path" in update:
        payload.pop("worktree_path")
    else:
        payload.update(update)
    try:
        with TestClient(app) as client:
            response = client.post("/api/fixes/plans", json=payload)
    finally:
        app.dependency_overrides.pop(fix_plan_routes.get_fix_planning_agent, None)

    assert response.status_code == 422
    assert response.json()["detail"]


def test_fix_plan_api_returns_not_found_for_missing_worktree(planning_context):
    _, _, report, manager, config = planning_context
    missing_worktree = config.worktree_root / "missing-worktree"
    agent = FixPlanningAgent(config, StubPlanningLLM(), manager)
    app.dependency_overrides[fix_plan_routes.get_fix_planning_agent] = lambda: agent
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/fixes/plans",
                json={
                    "bug_id": "insurance-premium",
                    "worktree_path": str(missing_worktree),
                    "root_cause_report": report.model_dump(mode="json"),
                },
            )
    finally:
        app.dependency_overrides.pop(fix_plan_routes.get_fix_planning_agent, None)

    assert response.status_code == 404


def test_fix_plan_api_returns_safe_error_for_corrupt_artifact(
    planning_context, monkeypatch
):
    _, _, _, _, config = planning_context
    store = FixArtifactStore(config.workspace_dir)
    store.write_json("fix-plans", "insurance-premium", "plan-v001.json", {})
    monkeypatch.setattr(fix_plan_routes, "settings", config)

    with TestClient(app) as client:
        response = client.get(
            "/api/fixes/plans/insurance-premium/latest"
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "Fix plan artifact is invalid"
