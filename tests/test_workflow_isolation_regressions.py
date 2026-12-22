from pathlib import Path

import pytest

from app.services.workflow_state_machine import (
    InvalidWorkflowTransition,
    WorkflowStateStore,
)


def test_workflow_state_is_persisted_separately_for_each_workflow(tmp_path: Path):
    store = WorkflowStateStore(tmp_path / "workspace")

    store.initialize("shared-bug", workflow_id="workflow-a")
    store.initialize("shared-bug", workflow_id="workflow-b")

    store.transition(
        "shared-bug",
        "PLAN_CREATED",
        actor="m2",
        plan_id="plan-a",
        plan_version=1,
        workflow_id="workflow-a",
    )
    store.transition(
        "shared-bug",
        "PLAN_CREATED",
        actor="m2",
        plan_id="plan-b",
        plan_version=2,
        workflow_id="workflow-b",
    )
    store.transition(
        "shared-bug",
        "PENDING_APPROVAL",
        actor="m2",
        workflow_id="workflow-a",
    )

    state_a = store.get_state("shared-bug", workflow_id="workflow-a")
    state_b = store.get_state("shared-bug", workflow_id="workflow-b")

    assert state_a is not None
    assert state_b is not None
    assert state_a.current_state == "PENDING_APPROVAL"
    assert state_a.plan_id == "plan-a"
    assert state_b.current_state == "PLAN_CREATED"
    assert state_b.plan_id == "plan-b"

    assert (
        tmp_path / "workspace" / "workflows" / "shared-bug"
        / "state-workflow-a.json"
    ).is_file()
    assert (
        tmp_path / "workspace" / "workflows" / "shared-bug"
        / "state-workflow-b.json"
    ).is_file()


def test_completed_workflow_a_does_not_block_workflow_b(tmp_path: Path):
    store = WorkflowStateStore(tmp_path / "workspace")

    store.initialize("shared-bug", workflow_id="workflow-a")
    store.transition(
        "shared-bug", "PLAN_CREATED", actor="m2",
        plan_id="plan-a", plan_version=1, workflow_id="workflow-a",
    )
    store.transition(
        "shared-bug", "PENDING_APPROVAL", actor="m2",
        workflow_id="workflow-a",
    )
    store.transition(
        "shared-bug", "APPROVED", actor="reviewer",
        plan_version=1, workflow_id="workflow-a",
    )
    store.transition(
        "shared-bug", "FIXING", actor="m3", workflow_id="workflow-a"
    )
    store.transition(
        "shared-bug", "TESTING", actor="m4", workflow_id="workflow-a"
    )
    store.transition(
        "shared-bug", "HUMAN_REVIEW", actor="m5", workflow_id="workflow-a"
    )
    store.transition(
        "shared-bug", "COMPLETED", actor="reviewer", workflow_id="workflow-a"
    )

    # A terminal state must remain terminal for A.
    with pytest.raises(InvalidWorkflowTransition):
        store.transition(
            "shared-bug", "PLAN_UPDATED", actor="m2",
            workflow_id="workflow-a",
        )

    # B starts independently even though A is already COMPLETED.
    store.initialize("shared-bug", workflow_id="workflow-b")
    store.transition(
        "shared-bug", "PLAN_CREATED", actor="m2",
        plan_id="plan-b", plan_version=2, workflow_id="workflow-b",
    )

    state_a = store.get_state("shared-bug", workflow_id="workflow-a")
    state_b = store.get_state("shared-bug", workflow_id="workflow-b")
    assert state_a is not None and state_a.current_state == "COMPLETED"
    assert state_b is not None and state_b.current_state == "PLAN_CREATED"


def test_legacy_workflow_keeps_state_json_without_workflow_id(tmp_path: Path):
    store = WorkflowStateStore(tmp_path / "workspace")

    store.initialize("legacy-bug")
    store.transition(
        "legacy-bug", "PLAN_CREATED", actor="m2", plan_id="legacy-plan"
    )

    state = store.get_state("legacy-bug")
    assert state is not None
    assert state.current_state == "PLAN_CREATED"
    assert (
        tmp_path / "workspace" / "workflows" / "legacy-bug" / "state.json"
    ).is_file()
