import pytest
from mcp import Client
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.config import Settings
from app.mcp_server import (
    _BearerTokenASGI,
    build_mcp_server,
)
from app.schemas.phase3 import WorkflowStatusResponse


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _settings(tmp_path, **overrides):
    values = {
        "_env_file": None,
        "workspace_dir": tmp_path / "workspace",
        "worktree_root": tmp_path / "worktrees",
        "mcp_allowed_repo_roots": str(tmp_path),
        "mcp_reviewer_id": "test-reviewer",
    }
    values.update(overrides)
    return Settings(**values)


@pytest.mark.anyio
async def test_mcp_sdk_discovers_expected_typed_tools(tmp_path):
    server = build_mcp_server(_settings(tmp_path))
    async with Client(server) as client:
        tools_result = await client.list_tools()

    tools = tools_result.tools
    names = {tool.name for tool in tools}
    assert {
        "analyze_bug",
        "create_worktree",
        "cleanup_worktree",
        "get_root_cause_report",
        "create_fix_plan",
        "get_fix_plan",
        "approve_fix_plan",
        "modify_code",
        "run_regression_tests",
        "get_test_report",
        "approve_final_changes",
        "create_pull_request",
        "get_bug_workflow_status",
    } <= names
    status_tool = next(tool for tool in tools if tool.name == "get_bug_workflow_status")
    assert status_tool.input_schema["properties"]["bug_id"]["type"] == "string"


@pytest.mark.anyio
async def test_mcp_sdk_invokes_existing_workflow_service_and_returns_structured_data(
    tmp_path, monkeypatch
):
    def fake_status(self, bug_id):
        return WorkflowStatusResponse(
            bug_id=bug_id,
            status="needs_input",
            details=["Business rule is missing."],
        )

    monkeypatch.setattr(
        "app.mcp_server.Phase3WorkflowService.get_status", fake_status
    )
    server = build_mcp_server(_settings(tmp_path))
    async with Client(server) as client:
        result = await client.call_tool(
            "get_bug_workflow_status", {"bug_id": "mcp-101"}
        )

    assert result.is_error is False
    assert result.structured_content == {
        "success": True,
        "data": {
            "bug_id": "mcp-101",
            "status": "needs_input",
            "plan_id": None,
            "plan_version": None,
            "code_change_id": None,
            "test_run_id": None,
            "test_only": False,
            "details": ["Business rule is missing."],
        },
        "error": None,
    }


@pytest.mark.anyio
async def test_mcp_tool_returns_structured_authorization_error(tmp_path):
    server = build_mcp_server(_settings(tmp_path))
    async with Client(server) as client:
        result = await client.call_tool(
            "approve_fix_plan",
            {
                "bug_id": "mcp-101",
                "plan_id": "a-plan",
                "plan_version": 1,
                "decision": "approved",
            },
        )

    assert result.is_error is False
    assert result.structured_content["success"] is False
    assert result.structured_content["error"]["code"] == "authorization_required"


@pytest.mark.anyio
async def test_mcp_pull_request_tool_requires_sensitive_operation_authorization(
    tmp_path,
):
    server = build_mcp_server(_settings(tmp_path))
    async with Client(server) as client:
        result = await client.call_tool(
            "create_pull_request",
            {
                "bug_id": "mcp-101",
                "plan_id": "a" * 36,
                "worktree_path": str(tmp_path / "worktrees" / "fix"),
                "repository": "acme/example",
                "base_branch": "main",
            },
        )

    assert result.structured_content["success"] is False
    assert result.structured_content["error"]["code"] == "authorization_required"


@pytest.mark.anyio
async def test_mcp_path_validation_rejects_files_outside_configured_roots(
    tmp_path,
):
    external = tmp_path.parent / f"{tmp_path.name}-outside"
    external.mkdir()
    server = build_mcp_server(_settings(tmp_path))
    async with Client(server) as client:
        result = await client.call_tool(
            "analyze_bug",
            {
                "bug_id": "mcp-101",
                "title": "Bug",
                "description": "Reproduce the issue.",
                "repo_path": str(external),
                "video_path": str(external / "recording.mp4"),
            },
        )

    assert result.structured_content["error"]["code"] == "invalid_input"
    external.rmdir()


def test_remote_mcp_transport_requires_bearer_auth():
    inner = Starlette(
        routes=[Route("/mcp", lambda _request: PlainTextResponse("ok"))]
    )
    protected = _BearerTokenASGI(inner, "operator-token")
    with TestClient(protected) as client:
        denied = client.get("/mcp")
        allowed = client.get(
            "/mcp", headers={"Authorization": "Bearer operator-token"}
        )

    assert denied.status_code == 401
    assert allowed.status_code == 200
    assert allowed.text == "ok"


@pytest.mark.anyio
async def test_mcp_create_worktree_uses_managed_worktree_service(tmp_path, monkeypatch):
    def fake_create(self, **kwargs):
        return {
            "bug_id": kwargs["bug_id"],
            "repository": str(kwargs["repo_path"]),
            "branch_name": kwargs["branch_name"] or f"fix/{kwargs['bug_id']}",
            "worktree_path": str(tmp_path / "worktrees" / kwargs["bug_id"]),
            "base_commit": "a" * 40,
            "status": "created",
        }

    monkeypatch.setattr("app.mcp_server.WorktreeService.create_worktree", fake_create)
    config = _settings(tmp_path, mcp_allow_local_sensitive_tools=True)
    server = build_mcp_server(config)
    async with Client(server) as client:
        result = await client.call_tool("create_worktree", {
            "bug_id": "mcp-201", "repo_path": str(tmp_path), "base_ref": "HEAD"
        })
    assert result.structured_content["success"] is True
    assert result.structured_content["data"]["branch_name"] == "fix/mcp-201"


@pytest.mark.anyio
async def test_mcp_cleanup_worktree_never_forces_dirty_cleanup(tmp_path, monkeypatch):
    calls = {}
    def fake_cleanup(self, **kwargs):
        calls.update(kwargs)
        return {"worktree_path": kwargs["worktree_path"], "status": "removed"}

    monkeypatch.setattr("app.mcp_server.WorktreeService.cleanup_worktree", fake_cleanup)
    config = _settings(tmp_path, mcp_allow_local_sensitive_tools=True)
    server = build_mcp_server(config)
    async with Client(server) as client:
        result = await client.call_tool("cleanup_worktree", {
            "repo_path": str(tmp_path),
            "worktree_path": str(tmp_path / "worktrees" / "repo" / "mcp-201"),
        })
    assert result.structured_content["success"] is True
    assert calls["force"] is False
