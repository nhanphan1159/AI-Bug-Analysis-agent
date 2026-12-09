from typing import Any, Literal

from pydantic import Field

from app.schemas.bug_report import BugAnalysisInput, StrictModel


class BacklogAttachmentReference(StrictModel):
    id: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=1024)
    size: int = Field(ge=0)
    download_path: str


class BacklogComment(StrictModel):
    id: int = Field(ge=1)
    content: str = ""
    author: str | None = None
    created_at: str | None = None


class BacklogIssueBundle(StrictModel):
    issue_id: int = Field(ge=1)
    issue_key: str = Field(min_length=1)
    issue_url: str
    project_id: int = Field(ge=1)
    project_key: str = Field(min_length=1)
    project_name: str | None = None
    summary: str = Field(min_length=1)
    description: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    comments: list[BacklogComment] = Field(default_factory=list)
    attachments: list[BacklogAttachmentReference] = Field(default_factory=list)


class BacklogAnalysisInputRequest(StrictModel):
    repo_path: str = Field(min_length=1, max_length=4096)


class BacklogIssueReference(StrictModel):
    provider: Literal["backlog"] = "backlog"
    issue_id: int = Field(ge=1)
    issue_key: str = Field(min_length=1)
    issue_url: str
    project_key: str = Field(min_length=1)


class BacklogAnalysisInputResult(StrictModel):
    processing_status: Literal["processed", "already_processed"]
    phase1_input: BugAnalysisInput
    source_issue: BacklogIssueReference
    comments: list[BacklogComment] = Field(default_factory=list)
    attachments: list[BacklogAttachmentReference] = Field(default_factory=list)
    issue_metadata: dict[str, Any] = Field(default_factory=dict)
