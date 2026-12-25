from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, model_validator

from app.schemas.bug_report import StrictModel


class BugWorkflowStartRequest(StrictModel):
    workflow_id: str = Field(
        default_factory=lambda: str(uuid4()),
        min_length=36,
        max_length=36,
        pattern=r"^[a-f0-9-]{36}$",
    )
    bug_id: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    repo_path: str = Field(min_length=1, max_length=4096)
    video_path: str = Field(min_length=1, max_length=4096)
    title: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=20000)
    backlog_issue_id_or_key: str | None = Field(default=None, max_length=100)
    base_ref: str = Field(default="HEAD", min_length=1, max_length=255)
    github_repository: str | None = Field(
        default=None,
        min_length=3,
        max_length=200,
        pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$",
    )
    github_base_branch: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
    )

    @model_validator(mode="after")
    def require_bug_description(self):
        if not self.backlog_issue_id_or_key and not (
            self.title and self.description
        ):
            raise ValueError(
                "title and description are required when no Backlog issue is supplied"
            )
        if bool(self.github_repository) != bool(self.github_base_branch):
            raise ValueError(
                "github_repository and github_base_branch must be set together"
            )
        return self


class BugWorkflowResumeRequest(StrictModel):
    rule: str | None = Field(default=None, min_length=1, max_length=4000)
    test_only: bool = False
    decision: Literal[
        "approved", "rejected", "changes_requested"
    ] | None = None
    comments: str = Field(default="", max_length=4000)


class WorkflowHistoryEvent(StrictModel):
    step: str = Field(min_length=1, max_length=100)
    status: str = Field(min_length=1, max_length=100)
    occurred_at: str
    details: dict[str, Any] = Field(default_factory=dict)


class BugWorkflowSnapshot(StrictModel):
    workflow_id: str
    bug_id: str
    status: str
    current_step: str | None = None
    paused_for: str | None = None
    error: str | None = None
    history: list[WorkflowHistoryEvent] = Field(default_factory=list)
    outputs: dict[str, Any] = Field(default_factory=dict)
