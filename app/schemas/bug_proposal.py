from typing import Literal

from pydantic import Field

from app.schemas.bug_report import BugAnalysisReport, StrictModel
from app.schemas.fix_plan import FixPlan
from app.schemas.phase3 import TestReport


class AppliedCodeChanges(StrictModel):
    status: Literal["applied", "needs_input", "not_applied"]
    applied_in_worktree: bool = False
    code_change_id: str | None = None
    summary: str
    changed_files: list[str] = Field(default_factory=list)
    diff: str = ""
    diff_sha256: str | None = None
    note: str | None = None


class HumanReview(StrictModel):
    status: Literal[
        "awaiting_final_approval", "awaiting_plan_approval", "blocked", "needs_input", "not_ready"
    ]
    worktree_path: str
    diff_sha256: str | None = None
    next_step: str


class BugAnalysisProposalResponse(BugAnalysisReport):
    bug_id: str
    fix_plan: FixPlan
    fix_plan_artifact_path: str
    code_changes: AppliedCodeChanges
    test_report: TestReport | None = None
    human_review: HumanReview
    test_cases: list[str]
    fix_summary: str
