from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from app.agents.approval_agent import ApprovalAgent
from app.agents.code_modification_agent import (
    CodeModificationAgent,
    CodeModificationBlockedError,
)
from app.agents.fix_planning_agent import FixPlanningAgent
from app.config import Settings
from app.errors import ProviderError
from app.schemas.fix_plan import (
    BusinessRuleValidation,
    FixPlan,
    FixPlanContent,
    FixPlanEvidence,
    PlannedFileChange,
    RegressionRisk,
    RootCauseVerification,
    TestRequirement,
    UnresolvedQuestion,
)
from app.schemas.phase3 import ApprovalDecisionRequest, BusinessRuleInputRequest
from app.services.execution_gate import authorize_m3_execution
from app.services.fix_artifact_store import FixArtifactStore
from app.services.fix_plan_workflow import FixPlanWorkflowService
from app.services.git_service import GitService
from app.services.repository_scanner import SourceDocument
from app.services.workflow_state_machine import (
    InvalidWorkflowTransition,
    WorkflowStateStore,
)
from app.services.worktree_service import WorktreeService


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        workspace_dir=tmp_path / "workspace",
        worktree_root=tmp_path / "worktrees",
        llm_provider="openai",
        llm_model="gpt-4o-mini",
        llm_api_key="test-key",
    )


def _base_plan(
    *,
    bug_id: str = "insurance-premium",
    plan_id: str | None = None,
    plan_version: int = 1,
    worktree_path: str = "/tmp/wt",
    repository: str = "/tmp/repo",
    branch_name: str = "fix/insurance-premium",
    source_commit: str = "a" * 40,
    status: str = "needs_input",
    br_status: str = "needs_input",
    br_rule: str | None = None,
    unresolved_questions: list[UnresolvedQuestion] | None = None,
    confidence_score: float | None = 0.8,
    uncertainties: list[str] | None = None,
) -> FixPlan:
    return FixPlan(
        plan_id=plan_id or str(uuid4()),
        plan_version=plan_version,
        bug_id=bug_id,
        status=status,
        repository=repository,
        worktree_path=worktree_path,
        branch_name=branch_name,
        source_commit=source_commit,
        root_cause_report_sha256="b" * 64,
        generated_at=datetime.now(timezone.utc),
        root_cause_verification=RootCauseVerification(
            status="supported",
            confidence_level="high",
            confidence_score=confidence_score,
            explanation="handleSubmit updates amount without recalculating premium.",
            evidence_ids=["ev-1"],
            verified_facts=["handleSubmit calls setAmount(Number(amount) + 100)"],
            llm_hypotheses=["Premium should update on submit"],
            missing_evidence=["Exact premium calculation formula"],
            uncertainties=uncertainties or ["Exact premium formula is unknown"],
        ),
        evidence=[
            FixPlanEvidence(
                evidence_id="ev-1",
                file_path="src/App.jsx",
                start_line=1,
                end_line=5,
                statement="handleSubmit only updates amount",
                code="const handleSubmit = () => {\n  setAmount(Number(amount) + 100);\n};",
            )
        ],
        files_to_modify=[
            PlannedFileChange(
                file_path="src/App.jsx",
                start_line=1,
                end_line=5,
                reason="Recalculate premium on submit",
                proposed_changes=["Update handleSubmit to recalculate premium"],
                evidence_ids=["ev-1"],
            )
        ],
        implementation_strategy=["Recalculate premium when amount changes"],
        risk_level="medium",
        regression_risks=[
            RegressionRisk(
                risk="Incorrect premium calculation",
                likelihood="high",
                mitigation="Confirm formula with product owner",
                evidence_ids=["ev-1"],
            )
        ],
        test_requirements=[
            TestRequirement(
                scenario="Submit updates amount and premium",
                test_type="regression",
                expected_result="Premium reflects confirmed formula",
                evidence_ids=["ev-1"],
            )
        ],
        acceptance_criteria=["Premium updates according to confirmed business rule"],
        complexity="low",
        complexity_rationale="Single component state update",
        uncertainties=uncertainties or ["Exact premium formula is unknown"],
        analysis_limitations=[],
        unresolved_questions=unresolved_questions or [],
        business_rule_validation=BusinessRuleValidation(
            status=br_status,
            required=True,
            rule=br_rule,
            source="report" if br_rule is None else "human_input",
            clarification_question="What is the exact premium calculation formula?",
        ),
    )


def test_fix_plan_rejects_inconsistent_needs_input_without_questions():
    """Insurance regression: needs_input + required=True must never have empty unresolved_questions."""
    plan = _base_plan(
        status="needs_input",
        br_status="needs_input",
        unresolved_questions=[],
        confidence_score=1.0,
    )
    assert len(plan.unresolved_questions) == 1
    assert plan.unresolved_questions[0].blocking is True
    assert plan.unresolved_questions[0].question_id == "br-missing-1"
    # Confidence score 1.0 must be downgraded when uncertainties/needs_input remain
    assert plan.root_cause_verification.confidence_score < 1.0


def test_validate_plan_requires_evidence_for_supported_root_cause():
    draft = FixPlanContent(
        root_cause_verification=RootCauseVerification(
            status="supported",
            confidence_level="high",
            explanation="Claimed supported without evidence",
            evidence_ids=[],
        ),
        evidence=[],
        files_to_modify=[],
        implementation_strategy=["Do something"],
        risk_level="low",
        regression_risks=[
            RegressionRisk(
                risk="None",
                likelihood="low",
                mitigation="Test",
            )
        ],
        test_requirements=[
            TestRequirement(
                scenario="Test",
                test_type="unit",
                expected_result="Passes",
            )
        ],
        acceptance_criteria=["Works"],
        complexity="low",
        complexity_rationale="Simple",
    )
    with pytest.raises(ProviderError, match="evidence IDs"):
        FixPlanningAgent._validate_plan(draft, {}, set())


def test_workflow_state_machine_lifecycle_and_persistence(tmp_path: Path):
    store = WorkflowStateStore(tmp_path / "workspace")
    state = store.initialize("bug-1", actor="orchestrator")
    assert state.current_state == "ANALYZED"

    store.transition("bug-1", "PLAN_CREATED", actor="m2", plan_id="p1", plan_version=1)
    store.transition("bug-1", "NEEDS_INPUT", actor="m2", reason="Missing formula")

    # NEEDS_INPUT must never transition directly to FIXING or APPROVED
    with pytest.raises(InvalidWorkflowTransition):
        store.transition("bug-1", "FIXING", actor="m3")
    with pytest.raises(InvalidWorkflowTransition):
        store.transition("bug-1", "APPROVED", actor="m5")

    store.transition("bug-1", "PLAN_UPDATED", actor="human", plan_version=2)
    store.transition("bug-1", "PENDING_APPROVAL", actor="m2", plan_version=2)
    store.transition("bug-1", "APPROVED", actor="reviewer", plan_version=2)

    # Reload from disk (simulating app restart)
    reloaded_store = WorkflowStateStore(tmp_path / "workspace")
    reloaded = reloaded_store.get_state("bug-1")
    assert reloaded is not None
    assert reloaded.current_state == "APPROVED"
    assert reloaded.approved_plan_version == 2
    assert len(reloaded.history) == 6

    # Updating plan invalidates previous approval
    reloaded_store.transition("bug-1", "PLAN_UPDATED", actor="human", plan_version=3)
    after_update = reloaded_store.get_state("bug-1")
    assert after_update is not None
    assert after_update.approved_plan_version is None


def test_m3_execution_gate_blocks_needs_input_and_allows_approved(tmp_path: Path):
    cfg = _make_settings(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    git = GitService()
    git._run(repo, ["init"])
    git._run(repo, ["config", "user.email", "test@example.com"])
    git._run(repo, ["config", "user.name", "Test User"])
    (repo / "src").mkdir()
    (repo / "src" / "App.jsx").write_text(
        "const handleSubmit = () => {\n  setAmount(Number(amount) + 100);\n};\n",
        encoding="utf-8",
    )
    git._run(repo, ["add", "."])
    git._run(repo, ["commit", "-m", "init"])
    base_commit = git.get_current_commit(repo)

    worktrees = WorktreeService(cfg.worktree_root)
    wt_meta = worktrees.create_worktree("insurance-premium", repo)

    artifacts = FixArtifactStore(cfg.workspace_dir)
    approvals = ApprovalAgent(cfg)

    # 1. Plan in needs_input -> M3 gate must block
    plan_v1 = _base_plan(
        worktree_path=wt_meta["worktree_path"],
        repository=wt_meta["repository"],
        branch_name=wt_meta["branch_name"],
        source_commit=base_commit,
        status="needs_input",
        br_status="needs_input",
    )
    artifacts.write_json(
        "fix-plans",
        "insurance-premium",
        "plan-v001.json",
        plan_v1.model_dump(mode="json"),
    )

    auth, _, _ = authorize_m3_execution(
        bug_id="insurance-premium",
        plan_id=plan_v1.plan_id,
        worktree_path=wt_meta["worktree_path"],
        artifacts=artifacts,
        worktrees=worktrees,
        git=git,
        approvals=approvals,
    )
    assert auth.authorized is False
    assert any("no_blocking_questions" in c for c in auth.failed_checks)
    assert any("business_rule_confirmed" in c for c in auth.failed_checks)

    # 2. Supply business rule -> plan v2 created, awaiting_human_review, still blocked until approved
    wf = FixPlanWorkflowService(cfg, worktrees=worktrees)
    plan_v2 = wf.provide_business_rule(
        "insurance-premium",
        plan_v1.plan_id,
        BusinessRuleInputRequest(
            rule="premium = amount * 0.12",
            reviewer="qa-lead",
        ),
    )
    assert plan_v2.plan_version == 2
    assert plan_v2.business_rule_validation.status == "verified"
    assert plan_v2.business_rule_validation.confirmed_at is not None
    assert plan_v2.business_rule_validation.related_plan_version == 2
    assert not any(q.blocking for q in plan_v2.unresolved_questions)

    auth_unapproved, _, _ = authorize_m3_execution(
        bug_id="insurance-premium",
        plan_id=plan_v2.plan_id,
        worktree_path=wt_meta["worktree_path"],
        artifacts=artifacts,
        worktrees=worktrees,
        git=git,
        approvals=approvals,
    )
    assert auth_unapproved.authorized is False
    assert any("plan_approved" in c for c in auth_unapproved.failed_checks)

    # 3. Approve plan v2 -> M3 gate authorizes
    approvals.record_decision(
        ApprovalDecisionRequest(
            bug_id="insurance-premium",
            plan_id=plan_v2.plan_id,
            plan_version=2,
            stage="plan",
            decision="approved",
            reviewer="qa-lead",
        )
    )
    auth_ok, _, _ = authorize_m3_execution(
        bug_id="insurance-premium",
        plan_id=plan_v2.plan_id,
        worktree_path=wt_meta["worktree_path"],
        artifacts=artifacts,
        worktrees=worktrees,
        git=git,
        approvals=approvals,
    )
    assert auth_ok.authorized is True
    assert auth_ok.failed_checks == []
