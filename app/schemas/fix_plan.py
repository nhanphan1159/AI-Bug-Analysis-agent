from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator, model_validator

from app.schemas.bug_report import BugAnalysisReport, StrictModel
from app.schemas.code_intelligence import BugAnalysisReportV2


RootCauseReport = BugAnalysisReportV2 | BugAnalysisReport


class UnresolvedQuestion(StrictModel):
    question_id: str = Field(min_length=1, max_length=100)
    question: str = Field(min_length=1, max_length=2000)
    reason: str = Field(min_length=1, max_length=2000)
    blocking: bool = True
    required_before: Literal[
        "fix_plan_approval", "code_modification", "testing", "completion"
    ] = "code_modification"
    related_files: list[str] = Field(default_factory=list)
    related_evidence_ids: list[str] = Field(default_factory=list)


class BusinessRuleValidation(StrictModel):
    status: Literal[
        "confirmed",
        "verified",
        "unverified",
        "needs_input",
        "not_required",
        "rejected",
    ] = "unverified"
    required: bool = True
    rule: str | None = Field(default=None, max_length=4000)
    source: Literal["report", "human_input", "test_fixture"] = "report"
    reviewer: str | None = Field(default=None, max_length=200)
    confirmed_at: datetime | None = None
    related_plan_version: int | None = Field(default=None, ge=1)
    test_only: bool = False
    clarification_question: str | None = Field(default=None, max_length=2000)


class FixPlanEvidence(StrictModel):
    evidence_id: str = Field(min_length=1, max_length=100)
    file_path: str = Field(min_length=1, max_length=4096)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    statement: str = Field(min_length=1)
    code: str = Field(min_length=1)


class RootCauseVerification(StrictModel):
    status: Literal["supported", "partially_supported", "unverified", "contradicted"]
    confidence_level: Literal["high", "medium", "low"]
    confidence_score: float | None = Field(
        default=None, ge=0.0, le=1.0, allow_inf_nan=False
    )
    explanation: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)
    verified_facts: list[str] = Field(default_factory=list)
    llm_hypotheses: list[str] = Field(default_factory=list)
    unverified_assumptions: list[str] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)


class PlannedFileChange(StrictModel):
    file_path: str = Field(min_length=1, max_length=4096)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    reason: str = Field(min_length=1)
    proposed_changes: list[str] = Field(min_length=1)
    evidence_ids: list[str] = Field(min_length=1)


class RegressionRisk(StrictModel):
    risk: str = Field(min_length=1)
    likelihood: Literal["low", "medium", "high", "unknown"]
    mitigation: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)


class TestRequirement(StrictModel):
    scenario: str = Field(min_length=1)
    test_type: Literal["unit", "integration", "regression", "manual"]
    expected_result: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)


class FixPlanContent(StrictModel):
    root_cause_verification: RootCauseVerification
    evidence: list[FixPlanEvidence] = Field(default_factory=list)
    files_to_modify: list[PlannedFileChange] = Field(default_factory=list)
    implementation_strategy: list[str] = Field(min_length=1)
    risk_level: Literal["low", "medium", "high", "unknown"]
    regression_risks: list[RegressionRisk] = Field(min_length=1)
    test_requirements: list[TestRequirement] = Field(min_length=1)
    acceptance_criteria: list[str] = Field(min_length=1)
    complexity: Literal["low", "medium", "high", "unknown"]
    complexity_rationale: str = Field(min_length=1)
    uncertainties: list[str] = Field(default_factory=list)
    analysis_limitations: list[str] = Field(default_factory=list)
    unresolved_questions: list[UnresolvedQuestion] = Field(default_factory=list)
    business_rule_validation: BusinessRuleValidation = Field(
        default_factory=BusinessRuleValidation
    )

    @field_validator("unresolved_questions", mode="before")
    @classmethod
    def _coerce_unresolved_questions(cls, value):
        if not isinstance(value, list):
            return value
        coerced = []
        for idx, item in enumerate(value, start=1):
            if isinstance(item, str) and item.strip():
                coerced.append({
                    "question_id": f"q-{idx}",
                    "question": item.strip(),
                    "reason": "Clarification required from analysis.",
                    "blocking": True,
                    "required_before": "code_modification",
                })
            elif isinstance(item, dict):
                coerced.append({
                    "question_id": item.get("question_id") or f"q-{idx}",
                    "question": item.get("question") or "Clarification required.",
                    "reason": item.get("reason") or "Clarification required from analysis.",
                    "blocking": item.get("blocking", True),
                    "required_before": item.get("required_before")
                    if item.get("required_before") in {
                        "fix_plan_approval",
                        "code_modification",
                        "testing",
                        "completion",
                    }
                    else "code_modification",
                    "related_files": item.get("related_files") or [],
                    "related_evidence_ids": item.get("related_evidence_ids") or [],
                })
            else:
                coerced.append(item)
        return coerced


class RootCauseReportSnapshot(StrictModel):
    root_cause_verification: RootCauseVerification
    evidence: list[FixPlanEvidence]
    files_to_modify: list[PlannedFileChange]
    implementation_strategy: list[str]
    risk_level: Literal["low", "medium", "high", "unknown"]
    regression_risks: list[RegressionRisk]
    test_requirements: list[TestRequirement]
    acceptance_criteria: list[str]
    complexity: Literal["low", "medium", "high", "unknown"]
    complexity_rationale: str
    uncertainties: list[str]
    analysis_limitations: list[str]
    bug_id: str
    status: Literal["needs_review", "awaiting_human_review", "approved", "blocked"]
    requires_human_approval: bool
    repository: str
    worktree_path: str
    branch_name: str
    source_commit: str
    root_cause_report_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    generated_at: datetime


RootCauseReportInput = RootCauseReport | RootCauseReportSnapshot


class FixPlanRequest(StrictModel):
    bug_id: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    worktree_path: str = Field(min_length=1, max_length=4096)
    root_cause_report: RootCauseReportInput


class FixPlan(FixPlanContent):
    plan_id: str = Field(min_length=1, max_length=100)
    plan_version: int = Field(ge=1)
    workflow_id: str | None = Field(default=None, min_length=36, max_length=36)
    bug_id: str
    status: Literal[
        "needs_input",
        "needs_review",
        "awaiting_human_review",
        "approved",
        "rejected",
        "blocked",
    ]
    requires_human_approval: Literal[True] = True
    repository: str
    worktree_path: str
    branch_name: str
    source_commit: str
    root_cause_report_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    generated_at: datetime

    @model_validator(mode="after")
    def _enforce_consistency(self):
        if (
            self.business_rule_validation.status == "needs_input"
            and self.business_rule_validation.required
            and not any(q.blocking for q in self.unresolved_questions)
        ):
            question_text = (
                self.business_rule_validation.clarification_question
                or "Confirm the required business rule before code modification."
            )
            self.unresolved_questions.append(
                UnresolvedQuestion(
                    question_id="br-missing-1",
                    question=question_text,
                    reason="Required business rule is missing or unconfirmed.",
                    blocking=True,
                    required_before="code_modification",
                    related_files=[c.file_path for c in self.files_to_modify],
                    related_evidence_ids=list(
                        self.root_cause_verification.evidence_ids
                    ),
                )
            )
        if (
            self.root_cause_verification.confidence_score is not None
            and self.root_cause_verification.confidence_score >= 1.0
            and (
                self.root_cause_verification.uncertainties
                or self.root_cause_verification.missing_evidence
                or self.business_rule_validation.status == "needs_input"
            )
        ):
            self.root_cause_verification.confidence_score = 0.85
        return self


class FixPlanResponse(StrictModel):
    bug_id: str
    status: Literal["success"]
    fix_plan: FixPlan
    artifact_path: str
