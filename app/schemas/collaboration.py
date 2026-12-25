from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from pydantic import Field, model_validator

from app.schemas.bug_report import StrictModel


AgentName = Literal[
    "bug-orchestrator",
    "bug-analyzer",
    "solution-architect",
    "bug-fixer",
    "test-engineer",
    "code-reviewer",
]

MessageType = Literal[
    "finding",
    "proposal",
    "objection",
    "response",
    "decision",
    "test-result",
    "review-finding",
    "repair-attempt",
]


class CollaborationEvidence(StrictModel):
    file_path: str = Field(min_length=1, max_length=4096)
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    excerpt: str = Field(min_length=1, max_length=4000)

    @model_validator(mode="after")
    def validate_line_range(self):
        if (
            self.start_line is not None
            and self.end_line is not None
            and self.end_line < self.start_line
        ):
            raise ValueError("Evidence end_line must be >= start_line")
        return self


class CollaborationMessage(StrictModel):
    message_id: str = Field(default_factory=lambda: str(uuid4()), min_length=36, max_length=36)
    agent: AgentName
    message_type: MessageType
    round_number: int = Field(ge=1, le=8)
    proposal_id: str | None = Field(default=None, max_length=100)
    response_to: str | None = Field(default=None, min_length=36, max_length=36)
    content: str = Field(min_length=1, max_length=12000)
    evidence: list[CollaborationEvidence] = Field(default_factory=list, max_length=40)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class CollaborationLog(StrictModel):
    workflow_id: str
    max_rounds: int = Field(ge=1, le=8)
    max_repair_attempts: int = Field(ge=0, le=5)
    current_round: int = Field(ge=0, le=8)
    retry_count: int = Field(ge=0, le=5)
    messages: list[CollaborationMessage] = Field(default_factory=list)
