from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class WorktreeCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bug_id: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    repo_path: Path
    branch_name: str | None = Field(default=None, min_length=1, max_length=255)
    base_ref: str = Field(default="HEAD", min_length=1, max_length=1024)


class WorktreeResponse(BaseModel):
    bug_id: str
    repository: str
    branch_name: str
    worktree_path: str
    base_commit: str
    status: str


class WorktreeCleanupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_path: Path
    worktree_path: Path
    force: bool = False


class WorktreeCleanupResponse(BaseModel):
    worktree_path: str
    status: str
