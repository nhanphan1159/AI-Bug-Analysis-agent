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
        "provide_business_rule",
        "approve_fix_plan",
        "modify_code",
        "get_code_change",
        "run_regression_tests",
        "get_test_report",
        "approve_final_changes",
        "create_pull_request",
        "get_bug_workflow_status",
    } <= names
    status_tool = next(tool for tool in tools if tool.name == "get_bug_workflow_status")
    assert status_tool.input_schema["properties"]["bug_id"]["type"] == "string"
    analyze_tool = next(tool for tool in tools if tool.name == "analyze_bug")
    assert "business_rule" in analyze_tool.input_schema["properties"]
    assert "business_rule" not in analyze_tool.input_schema.get("required", [])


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


@pytest.mark.anyio
async def test_mcp_analyze_bug_forwards_business_rule(tmp_path, monkeypatch):
    from app.schemas.bug_report import BugAnalysisReport

    repo = tmp_path / "repo"
    repo.mkdir()
    video = tmp_path / "demo.mp4"
    video.write_bytes(b"fake-mp4")
    captured = {}

    def fake_analyze(**kwargs):
        captured.update(kwargs)
        return BugAnalysisReport(
            bug_summary="Summary",
            reproduction_steps=["Step 1"],
            expected_behavior="Updated value",
            actual_behavior="Stale value",
            framework="react",
            relevant_files=[],
            root_cause_hypotheses=[],
            suggested_solutions=[],
            recommended_test_cases=[],
            unresolved_questions=[],
            overall_confidence=0.9,
            video_observations=[],
            analysis_limitations=[],
            business_rule=kwargs["business_rule"],
        )

    monkeypatch.setattr("app.mcp_server.run_bug_analysis", fake_analyze)
    server = build_mcp_server(_settings(tmp_path))
    async with Client(server) as client:
        result = await client.call_tool(
            "analyze_bug",
            {
                "bug_id": "mcp-br-1",
                "title": "Premium not updated",
                "description": "Changing amount leaves premium stale.",
                "repo_path": str(repo),
                "video_path": str(video),
                "business_rule": "premium = Number(amount) * 0.1",
            },
        )

    assert result.structured_content["success"] is True
    assert captured["business_rule"] == "premium = Number(amount) * 0.1"
    assert (
        result.structured_content["data"]["business_rule"]
        == "premium = Number(amount) * 0.1"
    )


@pytest.mark.anyio
async def test_mcp_provide_business_rule_requires_auth_and_uses_server_reviewer(
    tmp_path, monkeypatch
):
    from datetime import datetime, timezone
    from app.schemas.fix_plan import FixPlan

    # Disabled by default in stdio without MCP_ALLOW_LOCAL_SENSITIVE_TOOLS
    server_locked = build_mcp_server(_settings(tmp_path))
    async with Client(server_locked) as client:
        denied = await client.call_tool(
            "provide_business_rule",
            {
                "bug_id": "mcp-br-2",
                "plan_id": "plan-1",
                "rule": "premium = amount * 0.1",
            },
        )
    assert denied.structured_content["success"] is False
    assert denied.structured_content["error"]["code"] == "authorization_required"

    captured = {}

    def fake_provide(self, bug_id, plan_id, req):
        captured["bug_id"] = bug_id
        captured["plan_id"] = plan_id
        captured["request"] = req
        return FixPlan.model_validate({
            "plan_id": plan_id,
            "plan_version": 2,
            "bug_id": bug_id,
            "status": "awaiting_human_review",
            "root_cause_verification": {
                "status": "supported",
                "confidence_level": "high",
                "explanation": "Confirmed",
                "evidence_ids": ["e1"],
                "uncertainties": [],
            },
            "evidence": [],
            "files_to_modify": [],
            "implementation_strategy": ["Apply formula"],
            "risk_level": "low",
            "regression_risks": [
                {
                    "risk": "Rounding mismatch",
                    "likelihood": "low",
                    "mitigation": "Add unit test",
                }
            ],
            "test_requirements": [
                {
                    "scenario": "Amount update recalculates premium",
                    "test_type": "unit",
                    "expected_result": "premium equals amount * 0.1",
                }
            ],
            "acceptance_criteria": ["Premium updates when amount changes"],
            "complexity": "low",
            "complexity_rationale": "Single calculation change",
            "uncertainties": [],
            "unresolved_questions": [],
            "business_rule_validation": {
                "status": "verified",
                "required": True,
                "rule": req.rule,
                "source": "test_fixture" if req.test_only else "human_input",
                "reviewer": req.reviewer,
                "confirmed_at": datetime.now(timezone.utc).isoformat(),
                "related_plan_version": 2,
                "test_only": req.test_only,
            },
            "requires_human_approval": True,
            "repository": str(tmp_path),
            "worktree_path": str(tmp_path / "wt"),
            "branch_name": "fix/mcp-br-2",
            "source_commit": "a" * 40,
            "root_cause_report_sha256": "b" * 64,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "analysis_limitations": [],
        })

    monkeypatch.setattr(
        "app.mcp_server.FixPlanWorkflowService.provide_business_rule",
        fake_provide,
    )
    server = build_mcp_server(
        _settings(tmp_path, mcp_allow_local_sensitive_tools=True)
    )
    async with Client(server) as client:
        allowed = await client.call_tool(
            "provide_business_rule",
            {
                "bug_id": "mcp-br-2",
                "plan_id": "plan-1",
                "rule": "premium = amount * 0.1",
                "test_only": False,
            },
        )

    assert allowed.structured_content["success"] is True
    assert captured["bug_id"] == "mcp-br-2"
    assert captured["plan_id"] == "plan-1"
    assert captured["request"].reviewer == "test-reviewer"
    assert captured["request"].rule == "premium = amount * 0.1"
    assert allowed.structured_content["data"]["status"] == "awaiting_human_review"


@pytest.mark.anyio
async def test_mcp_get_code_change_reads_latest_report(tmp_path):
    from datetime import datetime, timezone
    from app.services.fix_artifact_store import FixArtifactStore

    cfg = _settings(tmp_path)
    store = FixArtifactStore(cfg.workspace_dir)
    diff_hash = "c" * 64
    store.write_json(
        "code-changes",
        "mcp-cc-1",
        "change-1.json",
        {
            "code_change_id": "change-1",
            "bug_id": "mcp-cc-1",
            "plan_id": "plan-1",
            "plan_version": 2,
            "test_only": False,
            "status": "applied",
            "summary": "Fixed calculation",
            "commit_before": "a" * 40,
            "commit_after": "a" * 40,
            "diff_before_sha256": "0" * 64,
            "diff_before": "",
            "diff_sha256": diff_hash,
            "diff": "--- a/src/app.js\n+++ b/src/app.js\n",
            "changed_files": [
                {
                    "file_path": "src/app.js",
                    "before_sha256": "1" * 64,
                    "after_sha256": "2" * 64,
                }
            ],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    server = build_mcp_server(cfg)
    async with Client(server) as client:
        result = await client.call_tool("get_code_change", {"bug_id": "mcp-cc-1"})

    assert result.structured_content["success"] is True
    assert result.structured_content["data"]["code_change_id"] == "change-1"
    assert result.structured_content["data"]["diff_sha256"] == diff_hash
