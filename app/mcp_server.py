import hmac
import logging
import re
from pathlib import Path
from typing import Annotated, Any, Callable, Literal

from mcp.server import MCPServer
from pydantic import Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from app.agents.approval_agent import ApprovalAgent, ApprovalError
from app.agents.bug_agent import run_bug_analysis
from app.agents.code_modification_agent import (
    CodeModificationAgent,
    CodeModificationError,
)
from app.agents.fix_planning_agent import FixPlanningAgent
from app.agents.testing_agent import TestRunnerError, TestingAgent
from app.config import Settings, settings
from app.observability import (
    configure_error_monitoring,
    configure_logging,
)
from app.errors import InputError, ProviderError
from app.schemas.bug_report import BugAnalysisInput, BugAnalysisReport
from app.schemas.fix_plan import FixPlan
from app.schemas.github import CreatePullRequestRequest, PullRequestReport
from app.schemas.mcp import (
    MCPAnalyzeBugRequest,
    MCPCreateWorktreeRequest,
    MCPCleanupWorktreeRequest,
    MCPApproveFinalRequest,
    MCPApprovePlanRequest,
    MCPProvideBusinessRuleRequest,
    MCPToolError,
    MCPToolResult,
    MCPWorktreeRequest,
)
from app.schemas.phase3 import (
    ApplyCodeRequest,
    ApplyCodeResult,
    ApprovalDecisionRequest,
    ApprovalRecord,
    BusinessRuleInputRequest,
    CodeChangeReport,
    TestReport,
    WorkflowStatusResponse,
)
from app.services.apply_code_service import ApplyCodeError, ApplyCodeService
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.fix_plan_workflow import (
    FixPlanWorkflowError,
    FixPlanWorkflowService,
)
from app.services.git_service import GitError
from app.services.phase3_workflow import Phase3WorkflowService
from app.services.pull_request_workflow import (
    PullRequestService,
    PullRequestWorkflowError,
)
from app.services.worktree_service import WorktreeError, WorktreeService
from app.integrations.backlog import (
    BacklogAPIError,
    BacklogConfigurationError,
)
from app.integrations.github import GitHubError


logger = logging.getLogger(__name__)
_BUG_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_MAX_VIDEO_BYTES = 100 * 1024 * 1024


class MCPAuthorizationError(RuntimeError):
    """A sensitive MCP tool requires an authenticated operator."""


class MCPTools:
    def __init__(self, config: Settings):
        self.config = config
        self.artifacts = FixArtifactStore(config.workspace_dir)
        self.allowed_roots = tuple(
            Path(item.strip()).expanduser().resolve()
            for item in config.mcp_allowed_repo_roots.split(",")
            if item.strip()
        )
        self.worktrees = WorktreeService(config.worktree_root)

    @staticmethod
    def _validate_bug_id(bug_id: str) -> None:
        if not _BUG_ID.fullmatch(bug_id):
            raise InputError("Bug ID is not a safe path segment")

    def _allowed_local_path(
        self, value: str, *, must_be_file: bool = False
    ) -> Path:
        path = Path(value).expanduser().resolve()
        if not self.allowed_roots or not any(
            path.is_relative_to(root) for root in self.allowed_roots
        ):
            raise InputError(
                "Path is outside MCP_ALLOWED_REPO_ROOTS"
            )
        if must_be_file and not path.is_file():
            raise InputError("Requested file does not exist")
        if not must_be_file and not path.is_dir():
            raise InputError("Requested directory does not exist")
        return path

    def _managed_worktree(self, bug_id: str, worktree_path: str) -> Path:
        self._validate_bug_id(bug_id)
        metadata = self.worktrees.inspect_managed_worktree_by_path(
            worktree_path, bug_id
        )
        return Path(metadata["worktree_path"])

    def _require_sensitive_access(self) -> None:
        if self.config.mcp_transport == "stdio":
            authorized = self.config.mcp_allow_local_sensitive_tools
        else:
            authorized = bool(
                self.config.mcp_auth_token.get_secret_value()
            )
        if not authorized:
            raise MCPAuthorizationError(
                "Sensitive tools are disabled; configure MCP_AUTH_TOKEN for "
                "Streamable HTTP or explicitly enable trusted local stdio access"
            )

    def analyze_bug(
        self,
        request: MCPAnalyzeBugRequest,
    ) -> BugAnalysisReport:
        self._validate_bug_id(request.bug_id)
        bug_input = BugAnalysisInput(
            title=request.title,
            description=request.description,
            repo_path=request.repo_path,
            business_rule=request.business_rule,
        )
        repository = self._allowed_local_path(bug_input.repo_path)
        video = self._allowed_local_path(request.video_path, must_be_file=True)
        if video.suffix.casefold() != ".mp4":
            raise InputError("Only MP4 files are supported")
        if video.stat().st_size > _MAX_VIDEO_BYTES:
            raise InputError("Video exceeds the 100 MiB limit")
        report = run_bug_analysis(
            title=bug_input.title,
            description=bug_input.description,
            video_path=video,
            repo_path=repository,
            config=self.config,
            business_rule=bug_input.business_rule,
        )
        self.artifacts.write_json(
            "mcp-reports",
            request.bug_id,
            "root-cause-report.json",
            report.model_dump(mode="json"),
        )
        return report

    def get_root_cause_report(self, bug_id: str) -> BugAnalysisReport:
        self._validate_bug_id(bug_id)
        path = self.artifacts.artifact_path(
            "mcp-reports", bug_id, "root-cause-report.json"
        )
        return BugAnalysisReport.model_validate(
            self.artifacts.read_json(path)
        )

    def create_worktree(self, request: MCPCreateWorktreeRequest) -> dict[str, str]:
        self._require_sensitive_access()
        self._validate_bug_id(request.bug_id)
        repository = self._allowed_local_path(request.repo_path)
        return self.worktrees.create_worktree(
            bug_id=request.bug_id,
            repo_path=repository,
            branch_name=request.branch_name,
            base_ref=request.base_ref,
        )

    def cleanup_worktree(self, request: MCPCleanupWorktreeRequest) -> dict[str, str]:
        self._require_sensitive_access()
        repository = self._allowed_local_path(request.repo_path)
        # MCP cleanup is deliberately non-forced: dirty worktrees must be reviewed first.
        return self.worktrees.cleanup_worktree(
            repo_path=repository,
            worktree_path=request.worktree_path,
            force=False,
        )

    def create_fix_plan(
        self, bug_id: str, worktree_path: str
    ) -> dict[str, Any]:
        worktree = self._managed_worktree(bug_id, worktree_path)
        report = self.get_root_cause_report(bug_id)
        plan, artifact_path = FixPlanningAgent(self.config).create_fix_plan(
            bug_id,
            worktree,
            report,
        )
        return {
            "fix_plan": plan.model_dump(mode="json"),
            "artifact_path": str(artifact_path),
        }

    def get_fix_plan(
        self, bug_id: str, plan_id: str | None = None
    ) -> FixPlan:
        self._validate_bug_id(bug_id)
        path = (
            self.artifacts.latest_plan_path(bug_id)
            if plan_id is None
            else self.artifacts.plan_path(bug_id, plan_id)
        )
        return FixPlan.model_validate(self.artifacts.read_json(path))

    def provide_business_rule(
        self, request: MCPProvideBusinessRuleRequest
    ) -> FixPlan:
        self._require_sensitive_access()
        if not self.config.mcp_reviewer_id.strip():
            raise MCPAuthorizationError(
                "MCP_REVIEWER_ID must identify the operator confirming the business rule"
            )
        return FixPlanWorkflowService(self.config).provide_business_rule(
            request.bug_id,
            request.plan_id,
            BusinessRuleInputRequest(
                rule=request.rule,
                reviewer=self.config.mcp_reviewer_id,
                test_only=request.test_only,
            ),
        )

    def approve_fix_plan(
        self, request: MCPApprovePlanRequest
    ) -> ApprovalRecord:
        self._require_sensitive_access()
        if not self.config.mcp_reviewer_id.strip():
            raise MCPAuthorizationError(
                "MCP_REVIEWER_ID must identify the approving operator"
            )
        return ApprovalAgent(self.config).record_decision(
            ApprovalDecisionRequest(
                bug_id=request.bug_id,
                plan_id=request.plan_id,
                plan_version=request.plan_version,
                stage="plan",
                decision=request.decision,
                reviewer=self.config.mcp_reviewer_id,
                comments=request.comments,
            )
        )

    def modify_code(
        self, request: MCPWorktreeRequest
    ) -> CodeChangeReport:
        self._require_sensitive_access()
        worktree = self._managed_worktree(
            request.bug_id, request.worktree_path
        )
        if not request.plan_id:
            raise InputError("plan_id is required for code modification")
        return CodeModificationAgent(self.config).modify(
            request.bug_id,
            request.plan_id,
            worktree,
        )

    def get_code_change(self, bug_id: str) -> CodeChangeReport:
        self._validate_bug_id(bug_id)
        path = self.artifacts.latest_report_path("code-changes", bug_id)
        return CodeChangeReport.model_validate(self.artifacts.read_json(path))

    def run_regression_tests(
        self, request: MCPWorktreeRequest
    ) -> TestReport:
        self._require_sensitive_access()
        worktree = self._managed_worktree(
            request.bug_id, request.worktree_path
        )
        if not request.plan_id:
            raise InputError("plan_id is required to run tests")
        return TestingAgent(self.config).run(
            request.bug_id,
            request.plan_id,
            worktree,
        )

    def get_test_report(self, bug_id: str) -> TestReport:
        self._validate_bug_id(bug_id)
        path = self.artifacts.latest_report_path("tests", bug_id)
        return TestReport.model_validate(self.artifacts.read_json(path))

    def approve_final_changes(
        self, request: MCPApproveFinalRequest
    ) -> ApprovalRecord:
        self._require_sensitive_access()
        if not self.config.mcp_reviewer_id.strip():
            raise MCPAuthorizationError(
                "MCP_REVIEWER_ID must identify the approving operator"
            )
        return ApprovalAgent(self.config).record_decision(
            ApprovalDecisionRequest(
                bug_id=request.bug_id,
                plan_id=request.plan_id,
                plan_version=request.plan_version,
                stage="final",
                decision=request.decision,
                reviewer=self.config.mcp_reviewer_id,
                comments=request.comments,
                diff_sha256=request.diff_sha256,
            )
        )

    def apply_approved_changes(self, request: ApplyCodeRequest) -> ApplyCodeResult:
        self._require_sensitive_access()
        return ApplyCodeService(self.config).apply(request)

    def create_pull_request(
        self, request: CreatePullRequestRequest
    ) -> PullRequestReport:
        self._require_sensitive_access()
        return PullRequestService(self.config).create_pull_request(request)

    def get_bug_workflow_status(
        self, bug_id: str
    ) -> WorkflowStatusResponse:
        self._validate_bug_id(bug_id)
        return Phase3WorkflowService(self.config).get_status(bug_id)


_EXPECTED_ERRORS = (
    MCPAuthorizationError,
    ApplyCodeError,
    InputError,
    ProviderError,
    ArtifactStoreError,
    WorktreeError,
    GitError,
    BacklogAPIError,
    BacklogConfigurationError,
    GitHubError,
    PullRequestWorkflowError,
    FixPlanWorkflowError,
    ApprovalError,
    CodeModificationError,
    TestRunnerError,
    ValidationError,
)


def _failure(exc: Exception) -> MCPToolResult:
    codes = (
        (MCPAuthorizationError, "authorization_required"),
        (ApplyCodeError, "apply_code_error"),
        (InputError, "invalid_input"),
        (ProviderError, "provider_error"),
        (ArtifactStoreError, "artifact_error"),
        (WorktreeError, "worktree_error"),
        (GitError, "git_error"),
        (FixPlanWorkflowError, "fix_plan_error"),
        (ApprovalError, "approval_error"),
        (CodeModificationError, "code_modification_error"),
        (TestRunnerError, "test_runner_error"),
        (BacklogAPIError, "backlog_error"),
        (BacklogConfigurationError, "backlog_configuration_error"),
        (GitHubError, "github_error"),
        (PullRequestWorkflowError, "pull_request_error"),
        (ValidationError, "validation_error"),
    )
    code = next(
        (name for error_type, name in codes if isinstance(exc, error_type)),
        "operation_error",
    )
    return MCPToolResult(
        success=False,
        error=MCPToolError(code=code, message=str(exc)[:2000]),
    )


async def _invoke(action: Callable[..., Any], *args: Any) -> MCPToolResult:
    try:
        value = await run_in_threadpool(action, *args)
    except _EXPECTED_ERRORS as exc:
        return _failure(exc)
    if hasattr(value, "model_dump"):
        data = value.model_dump(mode="json")
    elif isinstance(value, dict):
        data = value
    else:
        raise TypeError("MCP tool returned an unsupported result type")
    return MCPToolResult(success=True, data=data)


def build_mcp_server(config: Settings = settings) -> MCPServer:
    tools = MCPTools(config)
    server = MCPServer(
        name="AI Bug Analysis Agent",
        instructions=(
            "Use typed tools only. Paths are restricted to configured roots. "
            "Code modification and PR operations require persisted human approvals."
        ),
        version="0.1.0",
    )

    @server.tool(structured_output=True)
    async def analyze_bug(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        title: Annotated[str, Field(min_length=1, max_length=500)],
        description: Annotated[str, Field(min_length=1, max_length=20000)],
        repo_path: Annotated[str, Field(min_length=1, max_length=4096)],
        video_path: Annotated[str, Field(min_length=1, max_length=4096)],
        business_rule: Annotated[
            str | None, Field(max_length=4000, pattern=r"\S")
        ] = None,
    ) -> MCPToolResult:
        """Analyze a bug using a bounded local MP4 and an allowlisted repository."""
        try:
            request = MCPAnalyzeBugRequest(
                bug_id=bug_id,
                title=title,
                description=description,
                repo_path=repo_path,
                video_path=video_path,
                business_rule=business_rule,
            )
        except ValidationError as exc:
            return _failure(exc)
        return await _invoke(tools.analyze_bug, request)

    @server.tool(structured_output=True)
    async def get_root_cause_report(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
    ) -> MCPToolResult:
        """Get the persisted Phase 1 root-cause report for a bug ID."""
        return await _invoke(tools.get_root_cause_report, bug_id)

    @server.tool(structured_output=True)
    async def create_worktree(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        repo_path: Annotated[str, Field(min_length=1, max_length=4096)],
        branch_name: Annotated[str | None, Field(min_length=1, max_length=255)] = None,
        base_ref: Annotated[str, Field(min_length=1, max_length=255)] = "HEAD",
    ) -> MCPToolResult:
        """Create an isolated managed worktree from a clean allowlisted repository."""
        try:
            request = MCPCreateWorktreeRequest(
                bug_id=bug_id, repo_path=repo_path,
                branch_name=branch_name, base_ref=base_ref,
            )
        except ValidationError as exc:
            return _failure(exc)
        return await _invoke(tools.create_worktree, request)

    @server.tool(structured_output=True)
    async def cleanup_worktree(
        repo_path: Annotated[str, Field(min_length=1, max_length=4096)],
        worktree_path: Annotated[str, Field(min_length=1, max_length=4096)],
    ) -> MCPToolResult:
        """Remove a clean managed worktree; dirty worktrees are never force-removed."""
        try:
            request = MCPCleanupWorktreeRequest(
                repo_path=repo_path, worktree_path=worktree_path,
            )
        except ValidationError as exc:
            return _failure(exc)
        return await _invoke(tools.cleanup_worktree, request)

    @server.tool(structured_output=True)
    async def create_fix_plan(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        worktree_path: Annotated[str, Field(min_length=1, max_length=4096)],
    ) -> MCPToolResult:
        """Create an evidence-based fix plan in a managed worktree."""
        return await _invoke(tools.create_fix_plan, bug_id, worktree_path)

    @server.tool(structured_output=True)
    async def get_fix_plan(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_id: Annotated[str | None, Field(max_length=100)] = None,
    ) -> MCPToolResult:
        """Get a specific fix plan or the latest plan for a bug."""
        return await _invoke(tools.get_fix_plan, bug_id, plan_id)

    @server.tool(structured_output=True)
    async def provide_business_rule(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_id: Annotated[str, Field(min_length=1, max_length=100)],
        rule: Annotated[str, Field(min_length=1, max_length=4000, pattern=r"\S")],
        test_only: bool = False,
    ) -> MCPToolResult:
        """Record the configured human reviewer's confirmed business rule for a needs_input plan."""
        try:
            request = MCPProvideBusinessRuleRequest(
                bug_id=bug_id,
                plan_id=plan_id,
                rule=rule,
                test_only=test_only,
            )
        except ValidationError as exc:
            return _failure(exc)
        return await _invoke(tools.provide_business_rule, request)

    @server.tool(structured_output=True)
    async def approve_fix_plan(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_version: Annotated[int, Field(ge=1)],
        decision: Literal["approved", "rejected", "changes_requested"],
        comments: Annotated[str, Field(max_length=4000)] = "",
    ) -> MCPToolResult:
        """Record the configured human reviewer's plan decision."""
        try:
            request = MCPApprovePlanRequest(
                bug_id=bug_id,
                plan_id=plan_id,
                plan_version=plan_version,
                decision=decision,
                comments=comments,
            )
        except ValidationError as exc:
            return _failure(exc)
        return await _invoke(tools.approve_fix_plan, request)

    @server.tool(structured_output=True)
    async def modify_code(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_id: Annotated[str, Field(min_length=1, max_length=100)],
        worktree_path: Annotated[str, Field(min_length=1, max_length=4096)],
    ) -> MCPToolResult:
        """Apply changes only after the current M5 plan approval is valid."""
        try:
            request = MCPWorktreeRequest(
                bug_id=bug_id,
                plan_id=plan_id,
                worktree_path=worktree_path,
            )
        except ValidationError as exc:
            return _failure(exc)
        return await _invoke(tools.modify_code, request)

    @server.tool(structured_output=True)
    async def get_code_change(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
    ) -> MCPToolResult:
        """Get the latest persisted Phase 3 code change report and diff SHA256."""
        return await _invoke(tools.get_code_change, bug_id)

    @server.tool(structured_output=True)
    async def run_regression_tests(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_id: Annotated[str, Field(min_length=1, max_length=100)],
        worktree_path: Annotated[str, Field(min_length=1, max_length=4096)],
    ) -> MCPToolResult:
        """Run bounded Phase 3 checks in the managed worktree."""
        try:
            request = MCPWorktreeRequest(
                bug_id=bug_id,
                plan_id=plan_id,
                worktree_path=worktree_path,
            )
        except ValidationError as exc:
            return _failure(exc)
        return await _invoke(tools.run_regression_tests, request)

    @server.tool(structured_output=True)
    async def get_test_report(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
    ) -> MCPToolResult:
        """Get the latest persisted Phase 3 test report."""
        return await _invoke(tools.get_test_report, bug_id)

    @server.tool(structured_output=True)
    async def approve_final_changes(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_version: Annotated[int, Field(ge=1)],
        decision: Literal["approved", "rejected", "changes_requested"],
        diff_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")],
        comments: Annotated[str, Field(max_length=4000)] = "",
    ) -> MCPToolResult:
        """Record the configured human reviewer's final change decision."""
        try:
            request = MCPApproveFinalRequest(
                bug_id=bug_id,
                plan_id=plan_id,
                plan_version=plan_version,
                decision=decision,
                diff_sha256=diff_sha256,
                comments=comments,
            )
        except ValidationError as exc:
            return _failure(exc)
        return await _invoke(tools.approve_final_changes, request)

    @server.tool(structured_output=True)
    async def apply_approved_changes(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_version: Annotated[int | None, Field(ge=1)] = None,
        code_change_id: Annotated[str | None, Field(max_length=100)] = None,
        diff_sha256: Annotated[str | None, Field(pattern=r"^[a-f0-9]{64}$")] = None,
        target_branch: Annotated[str | None, Field(max_length=255)] = None,
    ) -> MCPToolResult:
        """Apply the exact final-approved Worktree patch to its original repository; never commits or pushes."""
        try:
            request = ApplyCodeRequest(
                bug_id=bug_id,
                plan_id=plan_id,
                plan_version=plan_version,
                code_change_id=code_change_id,
                diff_sha256=diff_sha256,
                target_branch=target_branch,
            )
        except ValidationError as exc:
            return _failure(exc)
        return await _invoke(tools.apply_approved_changes, request)

    @server.tool(structured_output=True)
    async def create_pull_request(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
        plan_id: Annotated[str, Field(min_length=36, max_length=36)],
        worktree_path: Annotated[str, Field(min_length=1, max_length=4096)],
        repository: Annotated[str, Field(min_length=3, max_length=200)],
        base_branch: Annotated[str, Field(min_length=1, max_length=255)],
        backlog_issue_id_or_key: Annotated[
            str | None, Field(max_length=100)
        ] = None,
        workflow_id: Annotated[str | None, Field(max_length=255)] = None,
    ) -> MCPToolResult:
        """Create a PR from the exact final-approved code and passing test report."""
        try:
            request = CreatePullRequestRequest(
                bug_id=bug_id,
                plan_id=plan_id,
                worktree_path=worktree_path,
                repository=repository,
                base_branch=base_branch,
                backlog_issue_id_or_key=backlog_issue_id_or_key,
                workflow_id=workflow_id,
            )
        except ValidationError as exc:
            return _failure(exc)
        return await _invoke(tools.create_pull_request, request)

    @server.tool(structured_output=True)
    async def get_bug_workflow_status(
        bug_id: Annotated[str, Field(min_length=1, max_length=100)],
    ) -> MCPToolResult:
        """Get the current human-gated workflow state for a bug."""
        return await _invoke(tools.get_bug_workflow_status, bug_id)

    return server


class _BearerTokenASGI:
    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = dict(scope.get("headers", []))
            authorization = headers.get(b"authorization", b"").decode(
                "latin-1"
            )
            supplied = authorization.removeprefix("Bearer ").strip()
            if not hmac.compare_digest(supplied, self.token):
                response = JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_remote_mcp_app(
    server: MCPServer, config: Settings = settings
) -> Any:
    token = config.mcp_auth_token.get_secret_value()
    if not token:
        raise ValueError("MCP_AUTH_TOKEN is required for Streamable HTTP")
    return _BearerTokenASGI(server.streamable_http_app(), token)


def main() -> None:
    configure_logging()
    configure_error_monitoring(settings)
    server = build_mcp_server(settings)
    if settings.mcp_transport == "stdio":
        server.run(transport="stdio")
        return
    import uvicorn

    app = create_remote_mcp_app(server, settings)
    uvicorn.run(app, host=settings.mcp_host, port=settings.mcp_port)


if __name__ == "__main__":
    main()
