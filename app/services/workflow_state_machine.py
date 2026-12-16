from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import Field

from app.schemas.bug_report import StrictModel
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore

_ALLOWED_ACTIONS: dict[str, set[str]] = {
    "needs_input": {"provide_business_rule", "reject_plan"},
    "needs_review": {"reject_plan", "request_plan_changes"},
    "awaiting_human_review": {
        "approve_plan",
        "reject_plan",
        "request_plan_changes",
    },
    "plan_approved": {"modify"},
    "code_modified": {"run_tests"},
    "testing": set(),
    "tested": {
        "approve_final",
        "reject_final",
        "request_final_changes",
    },
    "awaiting_final_approval": {
        "approve_final",
        "reject_final",
        "request_final_changes",
    },
    "approved": {"apply"},
    "applying": set(),
    "applied": set(),
    "failed": {"apply"},
    "completed": set(),
    "rejected": set(),
    "blocked": {"reject_final", "request_final_changes"},
}


class InvalidWorkflowTransition(RuntimeError):
    """A requested Phase 3 action is invalid for the current workflow state."""


def require_action(status: str, action: str) -> None:
    if action not in _ALLOWED_ACTIONS.get(status, set()):
        raise InvalidWorkflowTransition(
            f"Action '{action}' is not allowed while workflow is '{status}'"
        )


WORKFLOW_TRANSITIONS: dict[str, set[str]] = {
    "ANALYZED": {"PLAN_CREATED", "FAILED", "CANCELLED"},
    "PLAN_CREATED": {
        "NEEDS_INPUT",
        "PENDING_APPROVAL",
        "REJECTED",
        "FAILED",
        "CANCELLED",
    },
    "NEEDS_INPUT": {"PLAN_UPDATED", "REJECTED", "FAILED", "CANCELLED"},
    "PLAN_UPDATED": {
        "NEEDS_INPUT",
        "PENDING_APPROVAL",
        "REJECTED",
        "FAILED",
        "CANCELLED",
    },
    "PENDING_APPROVAL": {
        "APPROVED",
        "PLAN_UPDATED",
        "REJECTED",
        "FAILED",
        "CANCELLED",
    },
    "APPROVED": {"FIXING", "PLAN_UPDATED", "REJECTED", "FAILED", "CANCELLED"},
    "FIXING": {"TESTING", "FAILED", "CANCELLED"},
    "TESTING": {"HUMAN_REVIEW", "FAILED", "CANCELLED"},
    "HUMAN_REVIEW": {
        "COMPLETED",
        "PLAN_UPDATED",
        "REJECTED",
        "FAILED",
        "CANCELLED",
    },
    "FAILED": {"PLAN_UPDATED", "PENDING_APPROVAL", "FIXING", "TESTING", "CANCELLED"},
    "COMPLETED": set(),
    "REJECTED": set(),
    "CANCELLED": set(),
}


class WorkflowTransitionRecord(StrictModel):
    from_state: str | None = None
    to_state: str
    actor: str = Field(min_length=1, max_length=200)
    timestamp: datetime
    reason: str = ""
    plan_version: int | None = None


class PersistedWorkflowState(StrictModel):
    bug_id: str
    current_state: str
    plan_id: str | None = None
    plan_version: int | None = None
    approved_plan_version: int | None = None
    active_execution_id: str | None = None
    history: list[WorkflowTransitionRecord] = Field(default_factory=list)


class WorkflowStateStore:
    """Persists workflow lifecycle state and transition history per bug."""

    def __init__(self, workspace_dir: Path):
        self.workspace_dir = workspace_dir
        self.artifacts = FixArtifactStore(workspace_dir)

    def get_state(self, bug_id: str) -> PersistedWorkflowState | None:
        try:
            path = self.workspace_dir / "workflows" / bug_id / "state.json"
            if not path.exists():
                return None
            return PersistedWorkflowState.model_validate(self.artifacts.read_json(path))
        except ArtifactStoreError:
            return None

    def initialize(
        self,
        bug_id: str,
        initial_state: str = "ANALYZED",
        actor: str = "system",
        reason: str = "Workflow initialized",
    ) -> PersistedWorkflowState:
        if initial_state not in WORKFLOW_TRANSITIONS:
            raise InvalidWorkflowTransition(f"Unknown workflow state '{initial_state}'")
        now = datetime.now(timezone.utc)
        state = PersistedWorkflowState(
            bug_id=bug_id,
            current_state=initial_state,
            history=[
                WorkflowTransitionRecord(
                    from_state=None,
                    to_state=initial_state,
                    actor=actor,
                    timestamp=now,
                    reason=reason,
                )
            ],
        )
        self.artifacts.write_json(
            "workflows", bug_id, "state.json", state.model_dump(mode="json")
        )
        return state

    def transition(
        self,
        bug_id: str,
        to_state: str,
        actor: str,
        reason: str = "",
        plan_id: str | None = None,
        plan_version: int | None = None,
        invalidate_approval: bool = False,
    ) -> PersistedWorkflowState:
        with self.artifacts.lock("workflows", bug_id):
            state = self.get_state(bug_id)
            if state is None:
                raise InvalidWorkflowTransition(
                    f"No workflow state exists for bug '{bug_id}'"
                )
            allowed = WORKFLOW_TRANSITIONS.get(state.current_state, set())
            if to_state not in allowed:
                raise InvalidWorkflowTransition(
                    f"Transition '{state.current_state}' -> '{to_state}' is not allowed"
                )
            now = datetime.now(timezone.utc)
            record = WorkflowTransitionRecord(
                from_state=state.current_state,
                to_state=to_state,
                actor=actor,
                timestamp=now,
                reason=reason,
                plan_version=plan_version or state.plan_version,
            )
            approved_version = state.approved_plan_version
            if invalidate_approval or to_state == "PLAN_UPDATED":
                approved_version = None
            elif to_state == "APPROVED":
                approved_version = plan_version or state.plan_version

            updated = state.model_copy(
                update={
                    "current_state": to_state,
                    "plan_id": plan_id or state.plan_id,
                    "plan_version": plan_version or state.plan_version,
                    "approved_plan_version": approved_version,
                    "history": [*state.history, record],
                }
            )
            self.artifacts.write_json(
                "workflows", bug_id, "state.json", updated.model_dump(mode="json")
            )
            return updated
