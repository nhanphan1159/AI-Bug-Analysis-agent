import logging
from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Path as APIPath
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
import psycopg

from app.api.auth import require_workflow_operator
from app.config import settings
from app.agents.approval_agent import ApprovalError
from app.agents.code_modification_agent import CodeModificationError
from app.agents.testing_agent import TestRunnerError
from app.errors import InputError, MediaToolError, ProviderError
from app.integrations.backlog import BacklogError
from app.integrations.github import GitHubError
from app.schemas.collaboration import CollaborationLog, CollaborationMessage
from app.schemas.workflow import (
    BugWorkflowResumeRequest,
    BugWorkflowSnapshot,
    BugWorkflowStartRequest,
)
from app.services.fix_artifact_store import ArtifactStoreError
from app.services.fix_plan_workflow import FixPlanWorkflowError
from app.services.git_service import GitError
from app.services.pull_request_workflow import PullRequestWorkflowError
from app.services.worktree_service import WorktreeError
from app.workflows.bug_workflow import (
    BugWorkflowService,
    WorkflowConfigurationError,
    WorkflowConflictError,
    WorkflowError,
    WorkflowNotFoundError,
    WorkflowResumeError,
)
from app.workflows.job_queue import (
    WorkflowJobConflictError,
    WorkflowJobQueueError,
    WorkflowJobQueue,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/workflows", tags=["Workflows"])


def get_bug_workflow_service() -> BugWorkflowService:
    return BugWorkflowService(settings)


def _queued_snapshot(
    workflow_id: str,
    job: dict[str, str | None],
) -> BugWorkflowSnapshot | None:
    bug_id = job.get("bug_id")
    if not bug_id:
        return None
    status = job["status"]
    if status not in {"queued", "running", "failed"}:
        return None
    return BugWorkflowSnapshot(
        workflow_id=workflow_id,
        bug_id=bug_id,
        status=status or "queued",
        current_step="queued" if status in {"queued", "running"} else None,
        error=job.get("error"),
    )


def _raise_http_error(exc: Exception) -> NoReturn:
    if isinstance(exc, WorkflowNotFoundError):
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if isinstance(
        exc,
        (
            WorkflowConflictError,
            WorkflowResumeError,
            FixPlanWorkflowError,
            PullRequestWorkflowError,
            WorktreeError,
        ),
    ):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, WorkflowConfigurationError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, WorkflowJobConflictError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, (WorkflowJobQueueError, psycopg.Error)):
        logger.error("Durable workflow queue is unavailable")
        raise HTTPException(
            status_code=503, detail="Durable workflow queue is unavailable"
        ) from exc
    if isinstance(exc, BacklogError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(exc, GitHubError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(exc, ProviderError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(exc, InputError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, MediaToolError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(
        exc,
        (ApprovalError, CodeModificationError, TestRunnerError),
    ):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, (ArtifactStoreError, GitError)):
        logger.error("Workflow artifact or Git operation failed")
        raise HTTPException(
            status_code=500, detail="Workflow operation failed"
        ) from exc
    if isinstance(exc, ValidationError):
        logger.error("Workflow state failed schema validation")
        raise HTTPException(
            status_code=500, detail="Workflow state is invalid"
        ) from exc
    if isinstance(exc, WorkflowError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    raise exc


@router.post("", response_model=BugWorkflowSnapshot, status_code=202)
async def start_workflow(
    request: BugWorkflowStartRequest,
    service: Annotated[
        BugWorkflowService, Depends(get_bug_workflow_service)
    ],
) -> BugWorkflowSnapshot:
    try:
        if service.config.workflow_checkpointer == "postgres":
            queue = WorkflowJobQueue(service.config)
            job = queue.enqueue_start(request)
            try:
                return await run_in_threadpool(
                    service.get, request.workflow_id
                )
            except WorkflowNotFoundError:
                snapshot = _queued_snapshot(
                    request.workflow_id,
                    {**job, "bug_id": request.bug_id},
                )
                if snapshot:
                    return snapshot
                raise
        return await run_in_threadpool(service.start, request)
    except (
        WorkflowError,
        BacklogError,
        GitHubError,
        ProviderError,
        FixPlanWorkflowError,
        PullRequestWorkflowError,
        WorktreeError,
        GitError,
        ArtifactStoreError,
        ValidationError,
        InputError,
        MediaToolError,
        ApprovalError,
        CodeModificationError,
        TestRunnerError,
        WorkflowJobConflictError,
        WorkflowJobQueueError,
        psycopg.Error,
    ) as exc:
        _raise_http_error(exc)


@router.post(
    "/{workflow_id}/resume",
    response_model=BugWorkflowSnapshot,
)
async def resume_workflow(
    request: BugWorkflowResumeRequest,
    service: Annotated[
        BugWorkflowService, Depends(get_bug_workflow_service)
    ],
    workflow_id: Annotated[
        str,
        APIPath(min_length=36, max_length=36, pattern=r"^[a-f0-9-]{36}$"),
    ],
    _operator: Annotated[
        None, Depends(require_workflow_operator)
    ],
) -> BugWorkflowSnapshot:
    try:
        if service.config.workflow_checkpointer == "postgres":
            current = await run_in_threadpool(
                service.get, workflow_id
            )
            service.validate_resume(current.paused_for, request)
            WorkflowJobQueue(service.config).enqueue_resume(
                workflow_id, request
            )
            return await run_in_threadpool(service.get, workflow_id)
        return await run_in_threadpool(
            service.resume, workflow_id, request
        )
    except (
        WorkflowError,
        BacklogError,
        GitHubError,
        ProviderError,
        FixPlanWorkflowError,
        PullRequestWorkflowError,
        WorktreeError,
        GitError,
        ArtifactStoreError,
        ValidationError,
        InputError,
        MediaToolError,
        ApprovalError,
        CodeModificationError,
        TestRunnerError,
        WorkflowJobConflictError,
        WorkflowJobQueueError,
        psycopg.Error,
    ) as exc:
        _raise_http_error(exc)


@router.get(
    "/{workflow_id}",
    response_model=BugWorkflowSnapshot,
)
async def get_workflow(
    service: Annotated[
        BugWorkflowService, Depends(get_bug_workflow_service)
    ],
    workflow_id: Annotated[
        str,
        APIPath(min_length=36, max_length=36, pattern=r"^[a-f0-9-]{36}$"),
    ],
) -> BugWorkflowSnapshot:
    try:
        try:
            return await run_in_threadpool(service.get, workflow_id)
        except WorkflowNotFoundError:
            if service.config.workflow_checkpointer == "postgres":
                job = WorkflowJobQueue(service.config).latest_status(
                    workflow_id
                )
                if job:
                    snapshot = _queued_snapshot(workflow_id, job)
                    if snapshot:
                        return snapshot
            raise
    except (
        WorkflowError,
        ArtifactStoreError,
        ValidationError,
        WorkflowJobQueueError,
        psycopg.Error,
    ) as exc:
        _raise_http_error(exc)


@router.get(
    "/{workflow_id}/collaboration",
    response_model=CollaborationLog,
)
async def get_collaboration_log(
    service: Annotated[
        BugWorkflowService, Depends(get_bug_workflow_service)
    ],
    workflow_id: Annotated[
        str,
        APIPath(min_length=36, max_length=36, pattern=r"^[a-f0-9-]{36}$"),
    ],
) -> CollaborationLog:
    try:
        return await run_in_threadpool(
            service.collaboration_log, workflow_id
        )
    except (
        WorkflowError,
        ArtifactStoreError,
        ValidationError,
        WorkflowJobQueueError,
        psycopg.Error,
    ) as exc:
        _raise_http_error(exc)


@router.post(
    "/{workflow_id}/collaboration/messages",
    response_model=CollaborationLog,
)
async def record_collaboration_message(
    message: CollaborationMessage,
    service: Annotated[
        BugWorkflowService, Depends(get_bug_workflow_service)
    ],
    workflow_id: Annotated[
        str,
        APIPath(min_length=36, max_length=36, pattern=r"^[a-f0-9-]{36}$"),
    ],
    _operator: Annotated[
        None, Depends(require_workflow_operator)
    ],
) -> CollaborationLog:
    try:
        return await run_in_threadpool(
            service.record_collaboration_message,
            workflow_id,
            message,
        )
    except (
        WorkflowError,
        ArtifactStoreError,
        ValidationError,
        WorkflowJobQueueError,
        psycopg.Error,
    ) as exc:
        _raise_http_error(exc)
