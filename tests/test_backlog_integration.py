import os
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api.backlog_routes import get_backlog_service
from app.config import Settings
from app.integrations.backlog import (
    BacklogAPIError,
    BacklogClient,
    BacklogInputError,
    BacklogIntegrationService,
)
from app.main import app


def _client(
    handler,
    *,
    max_retries=2,
    max_comment_pages=3,
    max_attachment_bytes=1024,
    sleeps=None,
):
    return BacklogClient(
        "https://example.backlog.com",
        "test-api-key",
        max_retries=max_retries,
        max_comment_pages=max_comment_pages,
        max_attachment_bytes=max_attachment_bytes,
        transport=httpx.MockTransport(handler),
        sleep=(sleeps if sleeps is not None else []).append,
    )


def test_backlog_client_fetches_issue_metadata_comments_and_attachments():
    calls = []

    def handler(request):
        calls.append(request)
        assert request.headers["Backlog-API-Key"] == "test-api-key"
        assert "apiKey" not in request.url.params
        if request.url.path.endswith("/issues/BUG-1"):
            return httpx.Response(200, json={
                "id": 31,
                "issueKey": "BUG-1",
                "projectId": 7,
                "summary": "Checkout total is stale",
                "description": "Steps to reproduce.",
                "status": {"name": "Open"},
                "priority": {"name": "High"},
            })
        if request.url.path.endswith("/projects/7"):
            return httpx.Response(200, json={
                "id": 7,
                "projectKey": "BUG",
                "name": "Bug project",
            })
        if request.url.path.endswith("/issues/BUG-1/comments"):
            minimum = request.url.params.get("minId")
            if minimum is None:
                page = [
                    {"id": comment_id, "content": f"comment {comment_id}",
                     "createdUser": {"name": "Reporter"}}
                    for comment_id in range(1, 101)
                ]
            else:
                assert minimum == "101"
                page = [{"id": 101, "content": "last comment",
                         "createdUser": {"userId": "reporter"}}]
            return httpx.Response(200, json=page)
        if request.url.path.endswith("/issues/BUG-1/attachments"):
            return httpx.Response(200, json=[
                {"id": 9, "name": "recording.mp4", "size": 20}
            ])
        raise AssertionError(f"Unexpected request path: {request.url.path}")

    with _client(handler) as client:
        integration = BacklogIntegrationService(
            Settings(
                _env_file=None,
                workspace_dir=Path("/tmp/backlog-test-workspace"),
                backlog_base_url="https://example.backlog.com",
                backlog_api_key="test-api-key",
            ),
            client_factory=lambda base, key, **options: client,
        )
        issue = integration.get_issue("BUG-1")

    assert issue.issue_id == 31
    assert issue.issue_url == "https://example.backlog.com/view/BUG-1"
    assert issue.project_key == "BUG"
    assert issue.project_name == "Bug project"
    assert issue.metadata["status"]["name"] == "Open"
    assert len(issue.comments) == 101
    assert issue.comments[-1].author == "reporter"
    assert issue.attachments[0].id == 9
    assert issue.attachments[0].download_path.endswith("/attachments/9")
    assert any(request.url.params.get("minId") == "101" for request in calls)


def test_backlog_client_retries_rate_limited_get_and_honors_retry_after():
    calls = 0
    sleeps = []

    def handler(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, json={"id": 4})

    with _client(handler, sleeps=sleeps) as client:
        assert client.get_issue("BUG-4")["id"] == 4
    assert calls == 2
    assert sleeps == [2.0]


def test_backlog_client_caps_attachment_download_size():
    def handler(_request):
        return httpx.Response(200, content=b"too large")

    with _client(handler, max_attachment_bytes=4) as client:
        with pytest.raises(BacklogInputError, match="size limit"):
            client.download_attachment("BUG-1", 1)


def test_backlog_client_fails_after_retry_limit():
    def handler(_request):
        return httpx.Response(503)

    with _client(handler, max_retries=1) as client:
        with pytest.raises(BacklogAPIError, match="HTTP 503"):
            client.get_issue("BUG-1")


def test_backlog_analysis_input_is_idempotent_through_api(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/issues/BUG-1"):
            return httpx.Response(200, json={
                "id": 31,
                "issueKey": "BUG-1",
                "projectId": 7,
                "summary": "Checkout total is stale",
                "description": "Steps to reproduce.",
                "status": {"name": "Open"},
            })
        if request.url.path.endswith("/projects/7"):
            return httpx.Response(200, json={
                "id": 7,
                "projectKey": "BUG",
                "name": "Bug project",
            })
        if request.url.path.endswith("/issues/BUG-1/comments"):
            return httpx.Response(200, json=[
                {"id": 1, "content": "Expected a refreshed total.",
                 "createdUser": {"name": "Reporter"}}
            ])
        if request.url.path.endswith("/issues/BUG-1/attachments"):
            return httpx.Response(200, json=[
                {"id": 9, "name": "recording.mp4", "size": 20}
            ])
        raise AssertionError(f"Unexpected request path: {request.url.path}")

    settings = Settings(
        _env_file=None,
        workspace_dir=tmp_path / "workspace",
        backlog_base_url="https://example.backlog.com",
        backlog_api_key="test-api-key",
    )

    def client_factory(base_url, api_key, **options):
        return BacklogClient(
            base_url,
            api_key,
            transport=httpx.MockTransport(handler),
            sleep=lambda _delay: None,
            **options,
        )

    service = BacklogIntegrationService(settings, client_factory=client_factory)
    repo = tmp_path / "repo"
    repo.mkdir()
    app.dependency_overrides[get_backlog_service] = lambda: service
    try:
        with TestClient(app) as client:
            first = client.post(
                "/api/backlog/issues/BUG-1/analysis-input",
                json={"repo_path": str(repo)},
            )
            second = client.post(
                "/api/backlog/issues/BUG-1/analysis-input",
                json={"repo_path": str(repo)},
            )
        assert first.status_code == 200, first.text
        assert second.status_code == 200, second.text
    finally:
        app.dependency_overrides.pop(get_backlog_service, None)

    result = first.json()
    assert result["processing_status"] == "processed"
    assert result["phase1_input"] == {
        "title": "Checkout total is stale",
        "description": (
            "Steps to reproduce.\n\nBacklog comments:\n\n"
            "- [date unknown] Reporter: Expected a refreshed total."
        ),
        "repo_path": str(repo),
        "business_rule": None,
    }
    assert result["source_issue"] == {
        "provider": "backlog",
        "issue_id": 31,
        "issue_key": "BUG-1",
        "issue_url": "https://example.backlog.com/view/BUG-1",
        "project_key": "BUG",
    }
    assert result["attachments"][0]["id"] == 9
    assert second.json()["processing_status"] == "already_processed"
    assert calls.count("/api/v2/issues/BUG-1") == 1


@pytest.mark.provider
def test_backlog_provider_credentials_can_fetch_configured_test_issue():
    base_url = os.environ.get("BACKLOG_TEST_BASE_URL")
    api_key = os.environ.get("BACKLOG_TEST_API_KEY")
    issue_id = os.environ.get("BACKLOG_TEST_ISSUE_ID")
    if not (base_url and api_key and issue_id):
        pytest.skip(
            "Set BACKLOG_TEST_BASE_URL, BACKLOG_TEST_API_KEY, and "
            "BACKLOG_TEST_ISSUE_ID to run provider-backed Backlog tests"
        )
    with BacklogClient(base_url, api_key) as client:
        issue = client.get_issue(issue_id)
    assert issue.get("id")
    assert issue.get("issueKey")
