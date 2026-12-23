import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.agents.approval_agent import ApprovalAgent, ApprovalError
from app.agents.code_modification_agent import (
    CodeModificationAgent,
    CodeModificationError,
)
from app.agents.testing_agent import TestRunnerError, TestingAgent
from app.api.auth import require_workflow_operator
from app.config import settings
from app.errors import ProviderError
from app.schemas.phase3 import (
    ApplyCodeRequest,
    ApplyCodeResult,
    ApprovalDecisionRequest,
    ApprovalRecord,
    CodeChangeReport,
    CodeModificationRequest,
    TestReport,
    TestRunRequest,
    WorkflowStatusResponse,
)
from app.services.apply_code_service import (
    ApplyAlreadyAppliedError,
    ApplyApprovalError,
    ApplyApprovalMissingError,
    ApplyCodeService,
    ApplyDiffIntegrityError,
    ApplyGitConflictError,
    ApplyOperationError,
    ApplyRepositoryMissingError,
    ApplyWorktreeMissingError,
)
from app.services.fix_artifact_store import ArtifactStoreError
from app.services.git_service import GitError, GitUnavailableError
from app.services.phase3_workflow import Phase3WorkflowService
from app.services.worktree_service import (
    WorktreeError,
    WorktreeNotFoundError,
)
from app.services.workflow_state_machine import InvalidWorkflowTransition


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/fixes", tags=["Fixes"])


def get_code_modification_agent() -> CodeModificationAgent:
    return CodeModificationAgent(settings)


def get_testing_agent() -> TestingAgent:
    return TestingAgent(settings)


def get_approval_agent() -> ApprovalAgent:
    return ApprovalAgent(settings)


def get_workflow_service() -> Phase3WorkflowService:
    return Phase3WorkflowService(settings)


def get_apply_code_service() -> ApplyCodeService:
    return ApplyCodeService(settings)


@router.post("/code-modifications", response_model=CodeChangeReport)
async def modify_code(
    request: CodeModificationRequest,
    agent: Annotated[
        CodeModificationAgent, Depends(get_code_modification_agent)
    ],
) -> CodeChangeReport:
    try:
        return await run_in_threadpool(
            agent.modify,
            request.bug_id,
            request.plan_id,
            request.worktree_path,
        )
    except ProviderError as exc:
        logger.warning("Code modification proposal generation failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (CodeModificationError, InvalidWorkflowTransition) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorktreeNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorktreeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GitUnavailableError as exc:
        logger.error("Git is unavailable for code modification")
        raise HTTPException(status_code=503, detail="Git is unavailable") from exc
    except GitError as exc:
        logger.error("Git validation failed during code modification")
        raise HTTPException(status_code=500, detail="Worktree validation failed") from exc
    except ArtifactStoreError as exc:
        logger.error("Code change artifact persistence failed")
        raise HTTPException(status_code=500, detail="Code change could not be saved") from exc
    except ValidationError as exc:
        logger.error("Code modification artifact failed schema validation")
        raise HTTPException(status_code=500, detail="Phase 3 artifact is invalid") from exc
@router.get(
    "/{bug_id}/code-modifications/latest",
    response_model=CodeChangeReport,
)
async def get_latest_code_change(
    bug_id: str,
    agent: Annotated[
        CodeModificationAgent, Depends(get_code_modification_agent)
    ],
) -> CodeChangeReport:
    try:
        path = agent.artifacts.latest_report_path("code-changes", bug_id)
        return CodeChangeReport.model_validate(agent.artifacts.read_json(path))
    except ArtifactStoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        logger.error("Code change artifact failed schema validation")
        raise HTTPException(status_code=500, detail="Phase 3 artifact is invalid") from exc


@router.post("/tests/run", response_model=TestReport)
async def run_tests(
    request: TestRunRequest,
    agent: Annotated[TestingAgent, Depends(get_testing_agent)],
) -> TestReport:
    try:
        return await run_in_threadpool(
            agent.run,
            request.bug_id,
            request.plan_id,
            request.worktree_path,
        )
    except (TestRunnerError, InvalidWorkflowTransition) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorktreeNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorktreeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GitUnavailableError as exc:
        logger.error("Git is unavailable for test execution")
        raise HTTPException(status_code=503, detail="Git is unavailable") from exc
    except GitError as exc:
        logger.error("Git validation failed during test execution")
        raise HTTPException(status_code=500, detail="Worktree validation failed") from exc
    except ArtifactStoreError as exc:
        logger.error("Test report artifact persistence failed")
        raise HTTPException(status_code=500, detail="Test report could not be saved") from exc
    except ValidationError as exc:
        logger.error("Test execution artifact failed schema validation")
        raise HTTPException(status_code=500, detail="Phase 3 artifact is invalid") from exc


@router.get("/{bug_id}/tests/latest", response_model=TestReport)
async def get_latest_test_report(
    bug_id: str,
    agent: Annotated[TestingAgent, Depends(get_testing_agent)],
) -> TestReport:
    try:
        path = agent.artifacts.latest_report_path("tests", bug_id)
        return TestReport.model_validate(agent.artifacts.read_json(path))
    except ArtifactStoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        logger.error("Test report artifact failed schema validation")
        raise HTTPException(status_code=500, detail="Phase 3 artifact is invalid") from exc


@router.post("/approvals", response_model=ApprovalRecord)
async def record_approval(
    request: ApprovalDecisionRequest,
    agent: Annotated[ApprovalAgent, Depends(get_approval_agent)],
    _operator: Annotated[None, Depends(require_workflow_operator)],
) -> ApprovalRecord:
    reviewer = settings.workflow_reviewer_id.strip()
    if not reviewer:
        raise HTTPException(status_code=503, detail="Workflow reviewer is not configured")
    if request.reviewer != reviewer:
        raise HTTPException(status_code=403, detail="Approval reviewer is not authorized")
    try:
        return await run_in_threadpool(agent.record_decision, request)
    except (ApprovalError, InvalidWorkflowTransition) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (ArtifactStoreError, WorktreeError) as exc:
        logger.error("Approval artifact or worktree validation failed")
        raise HTTPException(status_code=500, detail="Approval could not be recorded") from exc
    except GitError as exc:
        logger.error("Git validation failed during approval")
        raise HTTPException(status_code=500, detail="Approval validation failed") from exc
    except ValidationError as exc:
        logger.error("Approval artifact failed schema validation")
        raise HTTPException(status_code=500, detail="Phase 3 artifact is invalid") from exc


@router.get(
    "/{bug_id}/approvals/latest",
    response_model=ApprovalRecord,
)
async def get_latest_final_approval(
    bug_id: str,
    agent: Annotated[ApprovalAgent, Depends(get_approval_agent)],
) -> ApprovalRecord:
    try:
        record = agent.latest_final_approval(bug_id)
    except (ArtifactStoreError, GitError, WorktreeError) as exc:
        logger.error("Latest approval could not be verified")
        raise HTTPException(status_code=500, detail="Approval verification failed") from exc
    except ValidationError as exc:
        logger.error("Latest approval artifact failed schema validation")
        raise HTTPException(status_code=500, detail="Phase 3 artifact is invalid") from exc
    if record is None:
        raise HTTPException(status_code=404, detail="No final approval exists")
    return record


@router.get(
    "/approvals/{bug_id}/{plan_id}/history",
    response_model=list[ApprovalRecord],
)
async def get_approval_history(
    bug_id: str,
    plan_id: str,
    agent: Annotated[ApprovalAgent, Depends(get_approval_agent)],
) -> list[ApprovalRecord]:
    try:
        return await run_in_threadpool(
            agent.approval_history, bug_id, plan_id
        )
    except (ArtifactStoreError, WorktreeError, GitError) as exc:
        logger.error("Approval history could not be verified")
        raise HTTPException(status_code=500, detail="Approval history is unavailable") from exc
    except ValidationError as exc:
        logger.error("Approval history failed schema validation")
        raise HTTPException(status_code=500, detail="Phase 3 artifact is invalid") from exc


@router.get("/{bug_id}/workflow", response_model=WorkflowStatusResponse)
async def get_workflow_status(
    bug_id: str,
    service: Annotated[
        Phase3WorkflowService, Depends(get_workflow_service)
    ],
) -> WorkflowStatusResponse:
    try:
        return await run_in_threadpool(service.get_status, bug_id)
    except ArtifactStoreError as exc:
        logger.error("Phase 3 workflow artifacts are invalid")
        raise HTTPException(status_code=500, detail="Workflow state is unavailable") from exc
    except ValidationError as exc:
        logger.error("Phase 3 workflow artifacts failed schema validation")
        raise HTTPException(status_code=500, detail="Phase 3 artifact is invalid") from exc


@router.post("/apply", response_model=ApplyCodeResult)
async def apply_approved_changes(
    request: ApplyCodeRequest,
    service: Annotated[ApplyCodeService, Depends(get_apply_code_service)],
) -> ApplyCodeResult:
    try:
        return await run_in_threadpool(service.apply, request)
    except (
        ApplyApprovalMissingError,
        ApplyWorktreeMissingError,
        ApplyRepositoryMissingError,
    ) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (
        ApplyApprovalError,
        ApplyDiffIntegrityError,
        ApplyGitConflictError,
        ApplyAlreadyAppliedError,
        InvalidWorkflowTransition,
    ) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GitUnavailableError as exc:
        logger.error("Git is unavailable for apply")
        raise HTTPException(status_code=503, detail="Git is unavailable") from exc
    except (ApplyOperationError, ArtifactStoreError, GitError, ValidationError) as exc:
        logger.error("Apply operation failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.get("/{bug_id}/apply/latest", response_model=ApplyCodeResult)
async def get_latest_apply_result(
    bug_id: str,
    service: Annotated[ApplyCodeService, Depends(get_apply_code_service)],
) -> ApplyCodeResult:
    try:
        result = await run_in_threadpool(service.get_latest_apply, bug_id)
    except (ArtifactStoreError, ValidationError) as exc:
        logger.error("Latest apply result is invalid")
        raise HTTPException(status_code=500, detail="Apply result is unavailable") from exc
    if result is None:
        raise HTTPException(status_code=404, detail="No apply record exists for this bug")
    return result
