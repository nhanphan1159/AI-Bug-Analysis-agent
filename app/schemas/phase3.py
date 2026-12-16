from datetime import datetime
from typing import Literal

from pydantic import Field

from app.schemas.bug_report import StrictModel


WorkflowStatus = Literal[
    "needs_input",
    "needs_review",
    "awaiting_human_review",
    "plan_approved",
    "code_modified",
    "testing",
    "tested",
    "awaiting_final_approval",
    "approved",
    "applying",
    "applied",
    "completed",
    "test_only_completed",
    "rejected",
    "blocked",
    "failed",
]


class CodeEdit(StrictModel):
    file_path: str = Field(min_length=1, max_length=4096)
    before_text: str = Field(min_length=1, max_length=20000)
    after_text: str = Field(max_length=20000)


class CodePatchProposal(StrictModel):
    summary: str = Field(min_length=1, max_length=2000)
    edits: list[CodeEdit] = Field(min_length=1, max_length=50)


class CodeModificationRequest(StrictModel):
    bug_id: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    plan_id: str = Field(min_length=1, max_length=100)
    worktree_path: str = Field(min_length=1, max_length=4096)


class TestRunRequest(CodeModificationRequest):
    pass


class ChangedFile(StrictModel):
    file_path: str
    before_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    after_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class CodeChangeReport(StrictModel):
    code_change_id: str
    bug_id: str
    plan_id: str
    plan_version: int = Field(ge=1)
    test_only: bool = False
    status: Literal["applied", "blocked"]
    summary: str
    commit_before: str
    commit_after: str
    diff_before_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    diff_before: str = Field(max_length=100000)
    diff_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    diff: str = Field(max_length=100000)
    changed_files: list[ChangedFile]
    patch_path: str | None = None
    report_path: str | None = None
    generated_at: datetime


CheckStatus = Literal[
    "passed", "failed", "not_run", "error", "timed_out", "blocked"
]
OverallTestStatus = CheckStatus


class TestExecution(StrictModel):
    category: Literal["build", "unit", "integration", "regression", "lint"]
    command: list[str] = Field(default_factory=list)
    status: CheckStatus
    exit_code: int | None = None
    duration_seconds: float = Field(ge=0)
    output_excerpt: str = Field(default="", max_length=12000)
    reason: str | None = None


class TestReport(StrictModel):
    test_run_id: str
    bug_id: str
    plan_id: str
    code_change_id: str
    plan_version: int = Field(ge=1)
    test_only: bool = False
    diff_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    commit_before: str
    commit_after: str
    build_status: CheckStatus
    unit_test_status: CheckStatus
    integration_test_status: CheckStatus
    regression_test_status: CheckStatus
    failed_tests: list[str] = Field(default_factory=list)
    skipped_tests: list[str] = Field(default_factory=list)
    executions: list[TestExecution] = Field(default_factory=list)
    logs_path: str | None = None
    generated_at: datetime
    overall_status: OverallTestStatus


class BusinessRuleInputRequest(StrictModel):
    rule: str = Field(min_length=1, max_length=4000)
    reviewer: str = Field(min_length=1, max_length=200)
    test_only: bool = False


class ApprovalDecisionRequest(StrictModel):
    bug_id: str = Field(min_length=1, max_length=100)
    plan_id: str = Field(min_length=1, max_length=100)
    plan_version: int = Field(ge=1)
    stage: Literal["plan", "final"]
    decision: Literal["approved", "rejected", "changes_requested"]
    reviewer: str = Field(min_length=1, max_length=200)
    code_change_id: str | None = Field(default=None, min_length=1, max_length=100)
    diff_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    comments: str = Field(default="", max_length=4000)


class ApprovalRecord(StrictModel):
    approval_id: str
    bug_id: str
    plan_id: str
    plan_version: int
    stage: Literal["plan", "final"]
    decision: Literal["approved", "rejected", "changes_requested"]
    reviewer: str
    plan_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    code_change_id: str | None = None
    worktree_path: str | None = None
    repository_path: str | None = None
    source_branch: str | None = None
    diff_sha256: str | None = None
    comments: str
    test_run_id: str | None = None
    test_only: bool = False
    valid: bool = True
    generated_at: datetime


ApplyStatus = Literal["applying", "applied", "failed"]


class ApplyCodeRequest(StrictModel):
    bug_id: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    plan_id: str = Field(min_length=1, max_length=100)
    plan_version: int | None = Field(default=None, ge=1)
    code_change_id: str | None = Field(default=None, min_length=1, max_length=100)
    diff_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    target_branch: str | None = Field(default=None, min_length=1, max_length=255)


class ApplyCodeResult(StrictModel):
    apply_id: str
    bug_id: str
    approval_id: str | None = None
    code_change_id: str
    plan_id: str
    plan_version: int = Field(ge=1)
    apply_status: ApplyStatus
    repository: str
    source_branch: str | None = None
    worktree_path: str
    changed_files: list[str] = Field(default_factory=list)
    diff_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    applied_at: datetime | None = None
    error_details: str | None = None


class WorkflowStatusResponse(StrictModel):
    bug_id: str
    status: WorkflowStatus
    plan_id: str | None = None
    plan_version: int | None = None
    code_change_id: str | None = None
    test_run_id: str | None = None
    test_only: bool = False
    details: list[str] = Field(default_factory=list)
