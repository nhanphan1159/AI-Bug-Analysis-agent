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
