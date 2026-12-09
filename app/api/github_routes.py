import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.api.auth import require_workflow_operator
from app.config import settings
from app.integrations.backlog import (
    BacklogAPIError,
    BacklogConfigurationError,
)
from app.integrations.github import (
    GitHubAPIError,
    GitHubConfigurationError,
    GitHubPermissionError,
    GitHubRepositoryNotAllowedError,
)
from app.schemas.github import (
    CreatePullRequestRequest,
    PullRequestCIStatus,
    PullRequestReport,
)
from app.services.fix_artifact_store import ArtifactStoreError
from app.services.pull_request_workflow import (
    PullRequestService,
    PullRequestWorkflowError,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/fixes", tags=["GitHub"])


def get_pull_request_service() -> PullRequestService:
    return PullRequestService(settings)


def _map_provider_error(exc: Exception) -> None:
    if isinstance(exc, PullRequestWorkflowError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, GitHubRepositoryNotAllowedError):
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if isinstance(exc, GitHubPermissionError):
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if isinstance(exc, GitHubConfigurationError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, GitHubAPIError):
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if exc.status_code in {401, 403}:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if exc.status_code == 429:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(exc, BacklogConfigurationError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, BacklogAPIError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(exc, ArtifactStoreError):
        logger.error("Pull request artifact access failed")
        raise HTTPException(
            status_code=500, detail="Pull request workflow state is unavailable"
        ) from exc
    if isinstance(exc, ValidationError):
        logger.error("Pull request artifact failed schema validation")
        raise HTTPException(
            status_code=500, detail="Pull request artifact is invalid"
        ) from exc
    raise exc


@router.post("/pull-requests", response_model=PullRequestReport)
async def create_pull_request(
    request: CreatePullRequestRequest,
    service: Annotated[
        PullRequestService, Depends(get_pull_request_service)
    ],
    _operator: Annotated[
        None, Depends(require_workflow_operator)
    ],
) -> PullRequestReport:
    try:
        return await run_in_threadpool(
            service.create_pull_request, request
        )
    except (
        PullRequestWorkflowError,
        GitHubAPIError,
        GitHubConfigurationError,
        GitHubPermissionError,
        GitHubRepositoryNotAllowedError,
        BacklogAPIError,
        BacklogConfigurationError,
        ArtifactStoreError,
        ValidationError,
    ) as exc:
        _map_provider_error(exc)


@router.get(
    "/{bug_id}/pull-requests/latest",
    response_model=PullRequestReport,
)
async def get_latest_pull_request(
    bug_id: str,
    service: Annotated[
        PullRequestService, Depends(get_pull_request_service)
    ],
) -> PullRequestReport:
    try:
        path = service.artifacts.latest_report_path(
            "pull-requests", bug_id
        )
        return PullRequestReport.model_validate(
            service.artifacts.read_json(path)
        )
    except (ArtifactStoreError, ValidationError) as exc:
        _map_provider_error(exc)


@router.get(
    "/{bug_id}/pull-requests/{plan_id}/ci",
    response_model=PullRequestCIStatus,
)
async def refresh_pull_request_ci(
    bug_id: str,
    plan_id: str,
    service: Annotated[
        PullRequestService, Depends(get_pull_request_service)
    ],
) -> PullRequestCIStatus:
    try:
        return await run_in_threadpool(
            service.refresh_ci, bug_id, plan_id
        )
    except (
        PullRequestWorkflowError,
        GitHubAPIError,
        GitHubConfigurationError,
        GitHubPermissionError,
        GitHubRepositoryNotAllowedError,
        ArtifactStoreError,
        ValidationError,
    ) as exc:
        _map_provider_error(exc)
