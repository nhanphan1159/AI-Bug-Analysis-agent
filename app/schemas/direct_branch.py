from pydantic import Field

from app.schemas.bug_report import StrictModel


class DirectBranchSessionCreateRequest(StrictModel):
    bug_id: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )
    repository_path: str = Field(min_length=1, max_length=4096)


class DirectBranchSessionResponse(StrictModel):
    session_id: str
    bug_id: str
    execution_mode: str
    repository_path: str
    branch_name: str
    source_commit: str
    created_at: str
    status: str
