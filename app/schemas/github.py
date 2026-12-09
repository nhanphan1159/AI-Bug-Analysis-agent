from datetime import datetime
from typing import Any, Literal

from pydantic import Field, HttpUrl

from app.schemas.bug_report import StrictModel


class CreatePullRequestRequest(StrictModel):
    bug_id: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    plan_id: str = Field(min_length=36, max_length=36)
    worktree_path: str = Field(min_length=1, max_length=4096)
    repository: str = Field(
        min_length=3,
        max_length=200,
        pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$",
    )
    base_branch: str = Field(min_length=1, max_length=255)
    backlog_issue_id_or_key: str | None = Field(default=None, max_length=100)
    workflow_id: str | None = Field(default=None, max_length=255)


class PullRequestReport(StrictModel):
    pull_request_id: int = Field(ge=1)
    number: int = Field(ge=1)
    url: HttpUrl
    repository: str
    branch_name: str
    base_branch: str
    base_sha: str = Field(pattern=r"^[a-f0-9]{40,64}$")
    commit_sha: str = Field(pattern=r"^[a-f0-9]{40,64}$")
    bug_id: str
    plan_id: str
    plan_version: int = Field(ge=1)
    code_change_id: str
    diff_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    test_run_id: str
    workflow_id: str | None = None
    backlog_issue_id_or_key: str | None = None
    backlog_issue_id: int | None = Field(default=None, ge=1)
    backlog_issue_key: str | None = None
    backlog_issue_url: HttpUrl | None = None
    ci_status: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class PullRequestCIStatus(StrictModel):
    repository: str
    pull_request_number: int = Field(ge=1)
    commit_sha: str = Field(pattern=r"^[a-f0-9]{40,64}$")
    state: Literal["success", "failure", "pending", "error", "unknown"]
    check_runs: list[dict[str, Any]] = Field(default_factory=list)
    commit_statuses: list[dict[str, Any]] = Field(default_factory=list)
    observed_at: datetime
