from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import workflow_routes
from app.config import Settings
from app.main import app
from app.schemas.collaboration import CollaborationEvidence, CollaborationMessage
from app.workflows.bug_workflow import (
    BugWorkflowService,
    WorkflowConflictError,
    WorkflowNodes,
    WorkflowResumeError,
    build_bug_workflow_graph,
)


def _message(**updates):
    values = {
        "agent": "bug-analyzer",
        "message_type": "finding",
        "round_number": 1,
        "content": "The handler only updates total state.",
        "evidence": [
            CollaborationEvidence(
                file_path="src/App.jsx",
                start_line=8,
                end_line=10,
                excerpt="setTotal(nextTotal);",
            )
        ],
    }
    values.update(updates)
    return CollaborationMessage(**values)


def _service_with_checkpoint(tmp_path, max_rounds=2):
    config = Settings(
        _env_file=None,
        app_env="development",
        workflow_sqlite_path=tmp_path / "workflows.sqlite",
        workflow_max_debate_rounds=max_rounds,
        workspace_dir=tmp_path / "workspace",
    )
    service = BugWorkflowService(config)
    workflow_id = str(uuid4())
    with service._checkpointer() as saver:
        graph = build_bug_workflow_graph(WorkflowNodes(config), saver)
        graph.update_state(
            service._config(workflow_id),
            {
                "workflow_id": workflow_id,
                "bug_id": "bug-1",
                "status": "running",
                "current_step": "analysis",
                "history": [],
            },
        )
    return service, workflow_id


def test_collaboration_messages_persist_in_existing_workflow_checkpoint(tmp_path):
    service, workflow_id = _service_with_checkpoint(tmp_path)
    first = _message()
    service.record_collaboration_message(workflow_id, first)
    response = _message(
        agent="solution-architect",
        message_type="objection",
        round_number=2,
        response_to=first.message_id,
        content="The finding does not yet rule out an indirect state update.",
        evidence=[],
    )

    persisted = service.record_collaboration_message(workflow_id, response)
    reloaded = BugWorkflowService(service.config).collaboration_log(workflow_id)

    assert persisted.current_round == 2
    assert len(reloaded.messages) == 2
    assert reloaded.messages[1].response_to == first.message_id
    assert reloaded.max_rounds == 2
    assert reloaded.max_repair_attempts == 3
    assert reloaded.retry_count == 0


def test_collaboration_log_includes_automatic_retry_count(tmp_path):
    service, workflow_id = _service_with_checkpoint(tmp_path)
    with service._checkpointer() as saver:
        graph = build_bug_workflow_graph(WorkflowNodes(service.config), saver)
        graph.update_state(
            service._config(workflow_id),
            {"repair_attempts": 2},
        )

    log = service.collaboration_log(workflow_id)

    assert log.retry_count == 2


def test_collaboration_log_rejects_round_beyond_configured_limit(tmp_path):
    service, workflow_id = _service_with_checkpoint(tmp_path, max_rounds=2)
    with pytest.raises(WorkflowResumeError, match="round limit"):
        service.record_collaboration_message(
            workflow_id,
            _message(round_number=3),
        )


def test_collaboration_log_bounds_repair_attempts(tmp_path):
    service, workflow_id = _service_with_checkpoint(tmp_path)
    service.config.workflow_max_repair_attempts = 1
    service.record_collaboration_message(
        workflow_id,
        _message(message_type="repair-attempt", content="Repair 1 after failed unit test."),
    )
    log = service.collaboration_log(workflow_id)
    assert log.retry_count == 1
    assert log.max_repair_attempts == 1
    with pytest.raises(WorkflowResumeError, match="repair-attempt limit"):
        service.record_collaboration_message(
            workflow_id,
            _message(
                message_id=str(uuid4()),
                message_type="repair-attempt",
                content="Repair 2 must be blocked.",
            ),
        )


def test_collaboration_log_rejects_unknown_response_and_duplicate_ids(tmp_path):
    service, workflow_id = _service_with_checkpoint(tmp_path)
    message = _message()
    service.record_collaboration_message(workflow_id, message)

    with pytest.raises(WorkflowResumeError, match="reference a stored message"):
        service.record_collaboration_message(
            workflow_id,
            _message(
                message_id=str(uuid4()),
                response_to=str(uuid4()),
                message_type="response",
            ),
        )
    with pytest.raises(WorkflowConflictError, match="already exists"):
        service.record_collaboration_message(workflow_id, message)


def test_collaboration_route_uses_checkpoint_service(tmp_path, monkeypatch):
    monkeypatch.setattr(workflow_routes.settings, "app_env", "development")
    service, workflow_id = _service_with_checkpoint(tmp_path)
    app.dependency_overrides[workflow_routes.get_bug_workflow_service] = lambda: service
    app.dependency_overrides[workflow_routes.require_workflow_operator] = lambda: None
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            response = client.post(
                f"/api/workflows/{workflow_id}/collaboration/messages",
                json={
                    "agent": "bug-analyzer",
                    "message_type": "finding",
                    "round_number": 1,
                    "content": "Confirmed source evidence.",
                    "evidence": [
                        {
                            "file_path": "src/App.jsx",
                            "start_line": 8,
                            "end_line": 10,
                            "excerpt": "setTotal(nextTotal);",
                        }
                    ],
                },
            )
            readback = client.get(
                f"/api/workflows/{workflow_id}/collaboration"
            )
        assert response.status_code == 200
        assert readback.status_code == 200
        assert readback.json()["current_round"] == 1
        assert readback.json()["messages"][0]["agent"] == "bug-analyzer"
    finally:
        app.dependency_overrides.pop(
            workflow_routes.get_bug_workflow_service, None
        )
        app.dependency_overrides.pop(
            workflow_routes.require_workflow_operator, None
        )


def test_collaboration_message_schema_rejects_reversed_evidence_lines():
    with pytest.raises(ValidationError, match="end_line"):
        CollaborationEvidence(
            file_path="src/App.jsx",
            start_line=12,
            end_line=8,
            excerpt="incorrect range",
        )


def test_copilot_custom_agents_have_supported_frontmatter_and_tools():
    root = Path(__file__).resolve().parents[1] / ".github" / "agents"
    expected_agents = {
        "bug-orchestrator",
        "bug-analyzer",
        "solution-architect",
        "bug-fixer",
        "test-engineer",
        "code-reviewer",
    }
    discovered = set()
    valid_tools = {"read", "search", "edit", "execute", "agent"}

    for path in root.glob("*.agent.md"):
        text = path.read_text(encoding="utf-8")
        assert text.startswith("---\n")
        _, frontmatter, body = text.split("---", maxsplit=2)
        metadata = yaml.safe_load(frontmatter)
        name = path.name.removesuffix(".agent.md")
        discovered.add(name)
        assert metadata["name"]
        assert metadata["description"]
        assert isinstance(metadata["tools"], list)
        assert set(metadata["tools"]).issubset(valid_tools)
        assert "handoffs" not in metadata
        assert len(body.strip()) > 100

    assert discovered == expected_agents
    orchestrator = (root / "bug-orchestrator.agent.md").read_text(encoding="utf-8")
    assert "Round 1" in orchestrator and "Round 2" in orchestrator
    assert "response_to" in orchestrator and "WORKFLOW_MAX_DEBATE_ROUNDS" in orchestrator
