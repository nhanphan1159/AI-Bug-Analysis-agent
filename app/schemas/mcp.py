from typing import Any, Literal

from pydantic import Field

from app.schemas.bug_report import StrictModel


class MCPToolError(StrictModel):
    code: str = Field(min_length=1, max_length=100)
    message: str = Field(min_length=1, max_length=2000)


class MCPToolResult(StrictModel):
    success: bool
    data: dict[str, Any] | None = None
    error: MCPToolError | None = None


class MCPApprovePlanRequest(StrictModel):
    bug_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    plan_id: str = Field(min_length=1, max_length=100)
    plan_version: int = Field(ge=1)
    decision: Literal["approved", "rejected", "changes_requested"]
    comments: str = Field(default="", max_length=4000)


class MCPApproveFinalRequest(MCPApprovePlanRequest):
    diff_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class MCPAnalyzeBugRequest(StrictModel):
    bug_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    title: str = Field(min_length=1, max_length=500, pattern=r"\S")
    description: str = Field(min_length=1, max_length=20000, pattern=r"\S")
    repo_path: str = Field(min_length=1, max_length=4096)
    video_path: str = Field(min_length=1, max_length=4096)
    business_rule: str | None = Field(default=None, max_length=4000, pattern=r"\S")


class MCPProvideBusinessRuleRequest(StrictModel):
    bug_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    plan_id: str = Field(min_length=1, max_length=100)
    rule: str = Field(min_length=1, max_length=4000, pattern=r"\S")
    test_only: bool = False


class MCPWorktreeRequest(StrictModel):
    bug_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    worktree_path: str = Field(min_length=1, max_length=4096)
    plan_id: str | None = Field(default=None, max_length=100)


class MCPCreateWorktreeRequest(StrictModel):
    bug_id: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    repo_path: str = Field(min_length=1, max_length=4096)
    branch_name: str | None = Field(default=None, min_length=1, max_length=255)
    base_ref: str = Field(default="HEAD", min_length=1, max_length=255)


class MCPCleanupWorktreeRequest(StrictModel):
    repo_path: str = Field(min_length=1, max_length=4096)
    worktree_path: str = Field(min_length=1, max_length=4096)
