from typing import Literal

from pydantic import Field

from app.schemas.bug_report import StrictModel


class ExecutionTargetRequest(StrictModel):
    mode: Literal["worktree", "direct_branch"] = "direct_branch"
    bug_id: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    repo_path: str = Field(min_length=1, max_length=4096)


class ExecutionTargetResponse(StrictModel):
    target_id: str
    mode: Literal["direct_branch"]
    bug_id: str
    repository: str
    branch_name: str
    base_commit: str
    working_tree_clean: bool
    status: Literal["ready"]
