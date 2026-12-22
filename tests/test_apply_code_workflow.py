from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.agents.approval_agent import ApprovalAgent, ApprovalError
from app.agents.code_modification_agent import CodeModificationAgent
from app.agents.fix_planning_agent import FixPlanningAgent
from app.agents.testing_agent import TestingAgent
from app.api import bug_routes, fix_plan_routes, phase3_routes
from app.config import Settings
from app.main import app
from app.schemas.bug_report import BugAnalysisReport, Frame, VideoAnalysis
from app.schemas.fix_plan import FixPlanContent
from app.schemas.phase3 import (
    ApplyCodeRequest,
    ApprovalDecisionRequest,
    BusinessRuleInputRequest,
    CodePatchProposal,
)
from app.services.apply_code_service import (
    ApplyAlreadyAppliedError,
    ApplyApprovalError,
    ApplyApprovalMissingError,
    ApplyCodeService,
    ApplyDiffIntegrityError,
    ApplyGitConflictError,
    ApplyOperationError,
    ApplyRepositoryMissingError,
    ApplyWorktreeMissingError,
)
from app.services.fix_artifact_store import FixArtifactStore
from app.services.fix_plan_workflow import FixPlanWorkflowService
from app.services.phase3_workflow import Phase3WorkflowService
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

EXPECTED_HANDLER = (
    "  const handleSubmit = () => {\n"
    "    const newAmount = Number(amount) + 100;\n"
    "    setAmount(newAmount);\n"
    "    setPremium(newAmount * 0.1);\n"
    "  };"
)


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()


class PlanningLLM:
    def generate(self, prompt, output_schema, frames):
        assert output_schema is FixPlanContent
        code = "\n".join(SOURCE.splitlines()[5:7])
        return output_schema.model_validate({
            "root_cause_verification": {
                "status": "supported",
                "confidence_level": "high",
                "explanation": "Submit updates amount but leaves premium unchanged.",
                "evidence_ids": ["ev-submit"],
                "uncertainties": [],
            },
            "evidence": [{
                "evidence_id": "ev-submit",
                "file_path": "src/App.jsx",
                "start_line": 6,
                "end_line": 7,
                "statement": "The handler updates amount but not premium.",
                "code": code,
            }],
            "files_to_modify": [{
                "file_path": "src/App.jsx",
                "start_line": 5,
                "end_line": 7,
                "reason": "The submit handler does not update premium.",
                "proposed_changes": [
                    "Compute newAmount and update both amount and premium."
                ],
                "evidence_ids": ["ev-submit"],
            }],
            "implementation_strategy": [
                "Use only the confirmed premium calculation rule: Premium = Number(amount) * 0.1."
            ],
            "risk_level": "low",
            "regression_risks": [{
                "risk": "Premium calculation mismatch.",
                "likelihood": "low",
                "mitigation": "Verify against confirmed business rule.",
                "evidence_ids": ["ev-submit"],
            }],
            "test_requirements": [{
                "scenario": "Submit an amount using the approved rule.",
                "test_type": "unit",
                "expected_result": "The premium equals newAmount * 0.1.",
                "evidence_ids": ["ev-submit"],
            }],
            "acceptance_criteria": [
                "const newAmount = Number(amount) + 100; setAmount(newAmount); setPremium(newAmount * 0.1);"
            ],
            "complexity": "low",
            "complexity_rationale": "One handler is in scope.",
            "uncertainties": [],
            "analysis_limitations": [],
        })


class ModificationLLM:
    def generate(self, prompt, output_schema, frames):
        assert output_schema is CodePatchProposal
        return output_schema.model_validate({
            "summary": "Update handleSubmit to compute newAmount and update premium.",
            "edits": [{
                "file_path": "src/App.jsx",
                "before_text": (
                    "  const handleSubmit = () => {\n"
                    "    setAmount(Number(amount) + 100);\n"
                    "  };"
                ),
                "after_text": EXPECTED_HANDLER,
            }],
        })


class E2EAnalysisLLM:
    def generate(self, prompt, output_schema, frames):
        if output_schema is VideoAnalysis:
            return VideoAnalysis.model_validate({
                "observations": [{
                    "timestamp": 1.0,
                    "observation": "Clicking submit updates amount but not premium.",
                }],
                "reproduction_steps": ["Submit the calculator form."],
                "search_terms": ["handleSubmit", "setPremium"],
                "limitations": ["Single frame test fixture."],
            })
        if output_schema is BugAnalysisReport:
            return BugAnalysisReport.model_validate({
                "bug_summary": "Insurance premium not updated.",
                "reproduction_steps": ["Submit the calculator form."],
                "expected_behavior": "Premium = Number(amount) * 0.1",
                "actual_behavior": "Amount changes and premium remains unchanged.",
                "framework": "unknown",
                "relevant_files": [{
                    "file_path": "src/App.jsx",
                    "reason": "Contains submit handler and premium state.",
                    "start_line": 3,
                    "end_line": 8,
                    "relevant_code": "\n".join(SOURCE.splitlines()[2:8]),
                }],
                "root_cause_hypotheses": [{
                    "description": "Submit updates amount but not premium.",
                    "evidence": ["src/App.jsx:6"],
                    "confidence": 0.95,
                }],
                "suggested_solutions": ["Update handleSubmit to setPremium(newAmount * 0.1)."],
                "recommended_test_cases": ["Submit and verify premium = newAmount * 0.1."],
                "unresolved_questions": [],
                "overall_confidence": 0.95,
                "video_observations": [{
                    "timestamp": 1.0,
                    "observation": "Clicking submit updates amount but not premium.",
                }],
                "analysis_limitations": [],
            })
        if output_schema is FixPlanContent:
            return PlanningLLM().generate(prompt, output_schema, frames)
        if output_schema is CodePatchProposal:
            return ModificationLLM().generate(prompt, output_schema, frames)
        raise AssertionError(f"Unexpected schema {output_schema}")


def _make_repo(tmp_path: Path, name: str = "bug-demo") -> tuple[Path, Path]:
    repository = tmp_path / name
    repository.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repository)],
        check=True,
        capture_output=True,
    )
    _git(repository, "config", "user.name", "Apply Test")
    _git(repository, "config", "user.email", "apply-test@example.invalid")
    source_path = repository / "src" / "App.jsx"
    source_path.parent.mkdir()
    source_path.write_text(SOURCE, encoding="utf-8")
    (repository / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    test_dir = repository / "tests"
    test_dir.mkdir()
    (test_dir / "test_premium.py").write_text(
        "from pathlib import Path\n\n"
        "def test_submit_updates_premium():\n"
        "    source = Path('src/App.jsx').read_text(encoding='utf-8')\n"
        "    assert 'setPremium(newAmount * 0.1)' in source\n",
        encoding="utf-8",
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "initial source")
    return repository, source_path


@pytest.fixture
def apply_context(tmp_path):
    repository, source_path = _make_repo(tmp_path)
    config = Settings(
        _env_file=None,
        workspace_dir=tmp_path / "workspace",
        worktree_root=tmp_path / "managed-worktrees",
        test_timeout_seconds=20,
    )
    worktrees = WorktreeService(config.worktree_root)
    bug_id = "insurance-premium-not-updated-test01"
    created = worktrees.create_worktree(bug_id, repository)
    worktree = Path(created["worktree_path"])

    report = BugAnalysisReport.model_validate({
        "bug_summary": "Insurance premium not updated.",
        "reproduction_steps": ["Submit the calculator form."],
        "expected_behavior": "Premium = Number(amount) * 0.1",
        "actual_behavior": "Amount changes and premium remains unchanged.",
        "framework": "react",
        "relevant_files": [{
            "file_path": "src/App.jsx",
            "reason": "Contains submit handler and premium state.",
            "start_line": 3,
            "end_line": 8,
            "relevant_code": "\n".join(SOURCE.splitlines()[2:8]),
        }],
        "root_cause_hypotheses": [{
            "description": "Submit updates amount but not premium.",
            "evidence": ["src/App.jsx:6"],
            "confidence": 0.95,
        }],
        "suggested_solutions": ["Update handleSubmit to setPremium(newAmount * 0.1)."],
        "recommended_test_cases": ["Submit and verify premium = newAmount * 0.1."],
        "unresolved_questions": [],
        "overall_confidence": 0.95,
        "video_observations": [],
        "analysis_limitations": [],
    })
    plan, _ = FixPlanningAgent(
        config, PlanningLLM(), worktrees
    ).create_fix_plan(bug_id, worktree, report)
    plan = FixPlanWorkflowService(config, worktrees).provide_business_rule(
        bug_id,
        plan.plan_id,
        BusinessRuleInputRequest(
            rule="Premium = Number(amount) * 0.1",
            reviewer="human-reviewer",
            test_only=False,
        ),
    )
    approvals = ApprovalAgent(config, worktrees)
    approvals.record_decision(
        ApprovalDecisionRequest(
            bug_id=bug_id,
            plan_id=plan.plan_id,
            plan_version=plan.plan_version,
            stage="plan",
            decision="approved",
            reviewer="human-reviewer",
        )
    )
    change = CodeModificationAgent(
        config, ModificationLLM(), worktrees, approvals
    ).modify(bug_id, plan.plan_id, worktree)
    test_report = TestingAgent(config, worktrees, approvals).run(
        bug_id, plan.plan_id, worktree
    )
    assert test_report.overall_status == "passed"
    # Verify original repository is still unmodified before final approval & apply
    assert source_path.read_text(encoding="utf-8") == SOURCE

    return {
        "bug_id": bug_id,
        "repository": repository,
        "source_path": source_path,
        "worktree": worktree,
        "worktrees": worktrees,
        "config": config,
        "plan": plan,
        "change": change,
        "test_report": test_report,
        "approvals": approvals,
        "service": ApplyCodeService(config, worktrees, approvals),
    }


def _approve_final(ctx, decision="approved"):
    return ctx["approvals"].record_decision(
        ApprovalDecisionRequest(
            bug_id=ctx["bug_id"],
            plan_id=ctx["plan"].plan_id,
            plan_version=ctx["plan"].plan_version,
            stage="final",
            decision=decision,
            reviewer="human-reviewer",
            code_change_id=ctx["change"].code_change_id,
            diff_sha256=ctx["change"].diff_sha256,
        )
    )


def test_1_approved_final_change_applies_to_original_repository(apply_context):
    approval = _approve_final(apply_context, "approved")
    assert approval.code_change_id == apply_context["change"].code_change_id
    assert approval.worktree_path == str(apply_context["worktree"])
    assert approval.repository_path == str(apply_context["repository"])
    assert approval.source_branch == "main"

    head_before = _git(apply_context["repository"], "rev-parse", "HEAD")
    result = apply_context["service"].apply(
        ApplyCodeRequest(
            bug_id=apply_context["bug_id"],
            plan_id=apply_context["plan"].plan_id,
            plan_version=apply_context["plan"].plan_version,
            code_change_id=apply_context["change"].code_change_id,
            diff_sha256=apply_context["change"].diff_sha256,
        )
    )

    assert result.apply_status == "applied"
    assert result.approval_id == approval.approval_id
    assert result.code_change_id == apply_context["change"].code_change_id
    assert result.changed_files == ["src/App.jsx"]
    assert result.diff_sha256 == apply_context["change"].diff_sha256
    assert result.applied_at is not None

    # Scenario 15: Original repository actually contains the expected code
    applied_content = apply_context["source_path"].read_text(encoding="utf-8")
    assert EXPECTED_HANDLER in applied_content
    assert "setPremium(newAmount * 0.1);" in applied_content

    # Worktree remains available after Apply
    assert apply_context["worktree"].exists()
    # No automatic commit occurred
    assert _git(apply_context["repository"], "rev-parse", "HEAD") == head_before
    # Workflow state is now "applied"
    wf = Phase3WorkflowService(apply_context["config"]).get_status(
        apply_context["bug_id"]
    )
    assert wf.status == "applied"


def test_2_rejected_approval_blocks_apply(apply_context):
    _approve_final(apply_context, "rejected")
    with pytest.raises(ApplyApprovalError, match="rejected"):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id=apply_context["bug_id"],
                plan_id=apply_context["plan"].plan_id,
            )
        )
    assert apply_context["source_path"].read_text(encoding="utf-8") == SOURCE


def test_3_missing_approval_blocks_apply(apply_context):
    with pytest.raises(ApplyApprovalMissingError, match="No final human approval"):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id=apply_context["bug_id"],
                plan_id=apply_context["plan"].plan_id,
            )
        )
    assert apply_context["source_path"].read_text(encoding="utf-8") == SOURCE


def test_4_wrong_bug_id_blocks_apply(apply_context):
    _approve_final(apply_context, "approved")
    with pytest.raises(ApplyApprovalError):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id="different-bug-id",
                plan_id=apply_context["plan"].plan_id,
            )
        )


def test_5_wrong_plan_id_blocks_apply(apply_context):
    _approve_final(apply_context, "approved")
    with pytest.raises(ApplyApprovalError):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id=apply_context["bug_id"],
                plan_id="00000000-0000-0000-0000-000000000000",
            )
        )


def test_6_wrong_plan_version_blocks_apply(apply_context):
    _approve_final(apply_context, "approved")
    with pytest.raises(ApplyApprovalError, match="plan_version"):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id=apply_context["bug_id"],
                plan_id=apply_context["plan"].plan_id,
                plan_version=apply_context["plan"].plan_version + 1,
            )
        )


def test_7_incorrect_diff_sha256_blocks_apply(apply_context):
    _approve_final(apply_context, "approved")
    with pytest.raises(ApplyDiffIntegrityError, match="diff_sha256"):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id=apply_context["bug_id"],
                plan_id=apply_context["plan"].plan_id,
                diff_sha256="0" * 64,
            )
        )


def test_8_modified_patch_after_approval_blocks_apply(apply_context):
    _approve_final(apply_context, "approved")
    # Tamper with the worktree file after final approval
    wt_file = apply_context["worktree"] / "src" / "App.jsx"
    wt_file.write_text(
        wt_file.read_text(encoding="utf-8") + "\n// tampered\n",
        encoding="utf-8",
    )
    with pytest.raises(ApplyDiffIntegrityError, match="modified after approval"):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id=apply_context["bug_id"],
                plan_id=apply_context["plan"].plan_id,
            )
        )
    assert apply_context["source_path"].read_text(encoding="utf-8") == SOURCE


def test_9_unrelated_uncommitted_changes_in_original_repo_blocks_apply(apply_context):
    _approve_final(apply_context, "approved")
    unrelated = apply_context["repository"] / "README.md"
    unrelated.write_text("user local edits\n", encoding="utf-8")
    with pytest.raises(ApplyGitConflictError, match="uncommitted changes"):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id=apply_context["bug_id"],
                plan_id=apply_context["plan"].plan_id,
            )
        )
    assert apply_context["source_path"].read_text(encoding="utf-8") == SOURCE
    assert unrelated.read_text(encoding="utf-8") == "user local edits\n"


def test_10_source_branch_incompatible_changes_blocks_apply(apply_context):
    _approve_final(apply_context, "approved")
    # Commit an incompatible change to src/App.jsx on main
    apply_context["source_path"].write_text(
        "export default function App() { return null; }\n",
        encoding="utf-8",
    )
    _git(apply_context["repository"], "add", "src/App.jsx")
    _git(apply_context["repository"], "commit", "-m", "conflicting main change")

    with pytest.raises(ApplyGitConflictError, match="incompatible changes"):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id=apply_context["bug_id"],
                plan_id=apply_context["plan"].plan_id,
            )
        )


def test_11_worktree_missing_fails_safely(apply_context):
    _approve_final(apply_context, "approved")
    apply_context["worktrees"].cleanup_worktree(
        apply_context["repository"],
        apply_context["worktree"],
        force=True,
    )
    with pytest.raises(ApplyWorktreeMissingError):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id=apply_context["bug_id"],
                plan_id=apply_context["plan"].plan_id,
            )
        )
    assert apply_context["source_path"].read_text(encoding="utf-8") == SOURCE


def test_12_already_applied_prevents_duplicate_application(apply_context):
    _approve_final(apply_context, "approved")
    req = ApplyCodeRequest(
        bug_id=apply_context["bug_id"],
        plan_id=apply_context["plan"].plan_id,
    )
    first = apply_context["service"].apply(req)
    assert first.apply_status == "applied"

    with pytest.raises(ApplyAlreadyAppliedError, match="already been applied"):
        apply_context["service"].apply(req)

    # Content is still applied once, not duplicated
    content = apply_context["source_path"].read_text(encoding="utf-8")
    assert content.count("setPremium(newAmount * 0.1);") == 1


def test_13_concurrent_apply_requests_only_apply_once(apply_context):
    _approve_final(apply_context, "approved")
    req = ApplyCodeRequest(
        bug_id=apply_context["bug_id"],
        plan_id=apply_context["plan"].plan_id,
    )

    def _run():
        return apply_context["service"].apply(req)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run)
        f2 = pool.submit(_run)
        results = []
        errors = []
        for fut in (f1, f2):
            try:
                results.append(fut.result())
            except ApplyAlreadyAppliedError as exc:
                errors.append(exc)

    assert len(results) == 1
    assert len(errors) == 1
    assert results[0].apply_status == "applied"
    assert (
        apply_context["source_path"]
        .read_text(encoding="utf-8")
        .count("setPremium(newAmount * 0.1);")
        == 1
    )


def test_14_git_apply_failure_keeps_original_repo_recoverable(apply_context, monkeypatch):
    _approve_final(apply_context, "approved")

    def _fail_verify(*args, **kwargs):
        raise ApplyOperationError("Simulated post-apply verification failure")

    monkeypatch.setattr(
        apply_context["service"], "_verify_applied_in_repository", _fail_verify
    )

    with pytest.raises(ApplyOperationError, match="Simulated"):
        apply_context["service"].apply(
            ApplyCodeRequest(
                bug_id=apply_context["bug_id"],
                plan_id=apply_context["plan"].plan_id,
            )
        )

    # Original repository was rolled back cleanly
    assert apply_context["source_path"].read_text(encoding="utf-8") == SOURCE
    assert _git(apply_context["repository"], "status", "--porcelain") == ""
    latest = apply_context["service"].get_latest_apply(apply_context["bug_id"])
    assert latest is not None
    assert latest.apply_status == "failed"
    assert "Simulated" in (latest.error_details or "")


def test_api_apply_endpoint_http_status_codes(apply_context):
    config = apply_context["config"]
    worktrees = apply_context["worktrees"]
    approvals = apply_context["approvals"]
    service = apply_context["service"]

    app.dependency_overrides[phase3_routes.get_apply_code_service] = lambda: service
    app.dependency_overrides[phase3_routes.get_approval_agent] = lambda: approvals
    app.dependency_overrides[phase3_routes.get_workflow_service] = (
        lambda: Phase3WorkflowService(config, approvals)
    )
    try:
        with TestClient(app) as client:
            # Missing approval -> 404
            missing = client.post(
                "/api/fixes/apply",
                json={
                    "bug_id": apply_context["bug_id"],
                    "plan_id": apply_context["plan"].plan_id,
                },
            )
            assert missing.status_code == 404

            # Approve -> 200
            _approve_final(apply_context, "approved")
            ok = client.post(
                "/api/fixes/apply",
                json={
                    "bug_id": apply_context["bug_id"],
                    "plan_id": apply_context["plan"].plan_id,
                },
            )
            assert ok.status_code == 200, ok.text
            payload = ok.json()
            assert payload["apply_status"] == "applied"
            assert payload["changed_files"] == ["src/App.jsx"]
            assert EXPECTED_HANDLER in apply_context["source_path"].read_text(
                encoding="utf-8"
            )

            # Already applied -> 409
            dup = client.post(
                "/api/fixes/apply",
                json={
                    "bug_id": apply_context["bug_id"],
                    "plan_id": apply_context["plan"].plan_id,
                },
            )
            assert dup.status_code == 409

            # Retrieve apply status -> 200
            latest = client.get(f"/api/fixes/{apply_context['bug_id']}/apply/latest")
            assert latest.status_code == 200
            assert latest.json()["apply_id"] == payload["apply_id"]
    finally:
        for dep in (
            phase3_routes.get_apply_code_service,
            phase3_routes.get_approval_agent,
            phase3_routes.get_workflow_service,
        ):
            app.dependency_overrides.pop(dep, None)


def test_end_to_end_analyze_to_apply_workflow(tmp_path, monkeypatch):
    repository, source_path = _make_repo(tmp_path, name="bug-demo")
    config = Settings(
        _env_file=None,
        workspace_dir=tmp_path / "workspace",
        worktree_root=tmp_path / "managed-worktrees",
        test_timeout_seconds=20,
    )
    worktrees = WorktreeService(config.worktree_root)
    approvals = ApprovalAgent(config, worktrees)
    llm = E2EAnalysisLLM()
    planner = FixPlanningAgent(config, llm, worktrees)
    code_agent = CodeModificationAgent(config, llm, worktrees, approvals)
    tester = TestingAgent(config, worktrees, approvals)
    apply_service = ApplyCodeService(config, worktrees, approvals)

    monkeypatch.setattr(bug_routes, "settings", config)
    monkeypatch.setattr(
        bug_routes,
        "validate_source_folder",
        lambda path: Path(path).resolve(),
    )
    monkeypatch.setattr(
        "app.agents.bug_agent.extract_video_frames",
        lambda *args, **kwargs: [
            Frame(timestamp=1.0, image_url="data:image/png;base64,AA==")
        ],
    )
    app.dependency_overrides[bug_routes.get_llm] = lambda: llm
    app.dependency_overrides[bug_routes.get_fix_planning_agent] = lambda: planner
    app.dependency_overrides[fix_plan_routes.get_fix_plan_workflow_service] = (
        lambda: FixPlanWorkflowService(config, worktrees)
    )
    app.dependency_overrides[phase3_routes.get_code_modification_agent] = (
        lambda: code_agent
    )
    app.dependency_overrides[phase3_routes.get_testing_agent] = lambda: tester
    app.dependency_overrides[phase3_routes.get_approval_agent] = lambda: approvals
    app.dependency_overrides[phase3_routes.get_apply_code_service] = (
        lambda: apply_service
    )
    app.dependency_overrides[phase3_routes.get_workflow_service] = (
        lambda: Phase3WorkflowService(config, approvals)
    )

    try:
        with TestClient(app) as client:
            # Step 1: Analyze Bug -> Fix Plan -> Worktree
            analyze_resp = client.post(
                "/api/bugs/analyze",
                data={
                    "title": "Insurance premium not updated",
                    "description": "Clicking submit updates amount but not premium.",
                    "repo_path": str(repository),
                    "business_rule": "Premium = Number(amount) * 0.1",
                },
                files={"video": ("demo.mp4", b"fake-mp4-bytes", "video/mp4")},
            )
            assert analyze_resp.status_code == 200, analyze_resp.text
            analyze_data = analyze_resp.json()
            bug_id = analyze_data["bug_id"]
            plan_id = analyze_data["fix_plan"]["plan_id"]
            worktree_path = analyze_data["fix_plan"]["worktree_path"]

            # Confirm business rule & approve fix plan
            rule_resp = client.post(
                f"/api/fixes/plans/{bug_id}/{plan_id}/business-rule",
                json={
                    "rule": "Premium = Number(amount) * 0.1",
                    "reviewer": "qa-lead",
                    "test_only": False,
                },
            )
            assert rule_resp.status_code == 200, rule_resp.text
            revised_plan = rule_resp.json()
            plan_id = revised_plan["plan_id"]
            plan_version = revised_plan["plan_version"]

            plan_approval_resp = client.post(
                "/api/fixes/approvals",
                json={
                    "bug_id": bug_id,
                    "plan_id": plan_id,
                    "plan_version": plan_version,
                    "stage": "plan",
                    "decision": "approved",
                    "reviewer": "qa-lead",
                },
            )
            assert plan_approval_resp.status_code == 200, plan_approval_resp.text

            # Generate Code Changes in worktree
            mod_resp = client.post(
                "/api/fixes/code-modifications",
                json={
                    "bug_id": bug_id,
                    "plan_id": plan_id,
                    "worktree_path": worktree_path,
                },
            )
            assert mod_resp.status_code == 200, mod_resp.text
            mod_data = mod_resp.json()
            code_change_id = mod_data["code_change_id"]
            diff_sha256 = mod_data["diff_sha256"]

            # Run Tests in worktree
            test_resp = client.post(
                "/api/fixes/tests/run",
                json={
                    "bug_id": bug_id,
                    "plan_id": plan_id,
                    "worktree_path": worktree_path,
                },
            )
            assert test_resp.status_code == 200, test_resp.text
            assert test_resp.json()["overall_status"] == "passed"

            # Original repo is still untouched before approval & apply
            assert source_path.read_text(encoding="utf-8") == SOURCE

            # Step 2: Human Final Approval
            approval_resp = client.post(
                "/api/fixes/approvals",
                json={
                    "bug_id": bug_id,
                    "plan_id": plan_id,
                    "plan_version": plan_version,
                    "stage": "final",
                    "decision": "approved",
                    "reviewer": "qa-lead",
                    "code_change_id": code_change_id,
                    "diff_sha256": diff_sha256,
                    "comments": "Verified premium rule and test results.",
                },
            )
            assert approval_resp.status_code == 200, approval_resp.text
            approval_data = approval_resp.json()
            assert approval_data["code_change_id"] == code_change_id
            assert approval_data["valid"] is True

            # Step 3: Apply Approved Changes to Original Repository
            apply_resp = client.post(
                "/api/fixes/apply",
                json={
                    "bug_id": bug_id,
                    "plan_id": plan_id,
                    "plan_version": plan_version,
                    "code_change_id": code_change_id,
                    "diff_sha256": diff_sha256,
                },
            )
            assert apply_resp.status_code == 200, apply_resp.text
            apply_data = apply_resp.json()
            assert apply_data["apply_status"] == "applied"
            assert apply_data["changed_files"] == ["src/App.jsx"]

            # Step 4: Verify Original Repository contains exact implementation
            final_source = source_path.read_text(encoding="utf-8")
            assert EXPECTED_HANDLER in final_source
            assert _git(repository, "status", "--porcelain").strip() == "M src/App.jsx"

            # Step 5: Verify Workflow Status & Apply Status endpoints
            wf_resp = client.get(f"/api/fixes/{bug_id}/workflow")
            assert wf_resp.status_code == 200
            assert wf_resp.json()["status"] == "applied"

            latest_apply = client.get(f"/api/fixes/{bug_id}/apply/latest")
            assert latest_apply.status_code == 200
            assert latest_apply.json()["apply_status"] == "applied"
            assert latest_apply.json()["apply_id"] == apply_data["apply_id"]
    finally:
        for dep in (
            bug_routes.get_llm,
            bug_routes.get_fix_planning_agent,
            fix_plan_routes.get_fix_plan_workflow_service,
            phase3_routes.get_code_modification_agent,
            phase3_routes.get_testing_agent,
            phase3_routes.get_approval_agent,
            phase3_routes.get_apply_code_service,
            phase3_routes.get_workflow_service,
        ):
            app.dependency_overrides.pop(dep, None)


def test_historical_apply_record_blocks_reapply_after_another_workflow_apply(
    apply_context, monkeypatch
):
    _approve_final(apply_context, "approved")
    request = ApplyCodeRequest(
        bug_id=apply_context["bug_id"],
        plan_id=apply_context["plan"].plan_id,
        plan_version=apply_context["plan"].plan_version,
        code_change_id=apply_context["change"].code_change_id,
        diff_sha256=apply_context["change"].diff_sha256,
    )
    first = apply_context["service"].apply(request)
    assert first.apply_status == "applied"

    # Simulate a later apply record belonging to workflow B. It must not hide
    # workflow A's earlier successful apply record.
    later_workflow_apply = first.model_copy(
        update={
            "apply_id": "apply-from-workflow-b",
            "code_change_id": "code-change-from-workflow-b",
            "plan_id": "plan-from-workflow-b",
            "diff_sha256": "b" * 64,
        }
    )
    apply_context["service"]._persist_result(later_workflow_apply)

    def _unexpected_git_validation(*args, **kwargs):
        pytest.fail("Duplicate apply must be detected before Git validation")

    monkeypatch.setattr(
        apply_context["service"],
        "_load_worktree_metadata",
        _unexpected_git_validation,
    )

    with pytest.raises(ApplyAlreadyAppliedError, match="already been applied"):
        apply_context["service"].apply(request)
