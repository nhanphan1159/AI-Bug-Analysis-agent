from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api import phase3_routes
from app.config import settings
from app.main import app


PAYLOAD = {
    "bug_id": "bug-1",
    "plan_id": "plan-1",
    "plan_version": 1,
    "stage": "plan",
    "decision": "approved",
    "reviewer": "trusted-reviewer",
}


class RecordingApprovalAgent:
    def __init__(self):
        self.requests = []

    def record_decision(self, request):
        self.requests.append(request)
        return {
            **request.model_dump(),
            "approval_id": "approval-1",
            "plan_sha256": "a" * 64,
            "generated_at": datetime.now(timezone.utc),
        }


def test_rest_approval_rejects_unauthenticated_request_before_recording(monkeypatch):
    monkeypatch.setattr(settings, "workflow_approval_token", SecretStr("operator-token"))
    monkeypatch.setattr(settings, "workflow_reviewer_id", "trusted-reviewer")
    agent = RecordingApprovalAgent()
    app.dependency_overrides[phase3_routes.get_approval_agent] = lambda: agent
    try:
        with TestClient(app) as client:
            response = client.post("/api/fixes/approvals", json=PAYLOAD)
        assert response.status_code == 401
        assert agent.requests == []
    finally:
        app.dependency_overrides.pop(phase3_routes.get_approval_agent, None)


def test_rest_approval_rejects_spoofed_reviewer(monkeypatch):
    monkeypatch.setattr(settings, "workflow_approval_token", SecretStr("operator-token"))
    monkeypatch.setattr(settings, "workflow_reviewer_id", "trusted-reviewer")
    agent = RecordingApprovalAgent()
    app.dependency_overrides[phase3_routes.get_approval_agent] = lambda: agent
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/fixes/approvals",
                headers={"Authorization": "Bearer operator-token"},
                json={**PAYLOAD, "reviewer": "someone-else"},
            )
        assert response.status_code == 403
        assert agent.requests == []
    finally:
        app.dependency_overrides.pop(phase3_routes.get_approval_agent, None)


@pytest.mark.parametrize(
    ("token", "reviewer", "header", "status"),
    [
        ("operator-token", "trusted-reviewer", "Bearer wrong", 401),
        ("", "trusted-reviewer", "Bearer operator-token", 503),
        ("operator-token", "", "Bearer operator-token", 503),
        ("operator-token", "trusted-reviewer", "Bearer operator-token", 200),
    ],
)
def test_rest_approval_requires_configured_operator_and_reviewer(
    monkeypatch, token, reviewer, header, status
):
    monkeypatch.setattr(settings, "workflow_approval_token", SecretStr(token))
    monkeypatch.setattr(settings, "workflow_reviewer_id", reviewer)
    agent = RecordingApprovalAgent()
    app.dependency_overrides[phase3_routes.get_approval_agent] = lambda: agent
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/fixes/approvals",
                headers={"Authorization": header},
                json=PAYLOAD,
            )
        assert response.status_code == status
        assert len(agent.requests) == (1 if status == 200 else 0)
        if status == 200:
            assert response.json()["reviewer"] == "trusted-reviewer"
    finally:
        app.dependency_overrides.pop(phase3_routes.get_approval_agent, None)
