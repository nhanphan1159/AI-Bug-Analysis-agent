import logging
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.errors import InputError
from app.integrations.backlog import (
    BacklogAPIError,
    BacklogConfigurationError,
    BacklogDuplicateError,
    BacklogInputError,
    BacklogIntegrationService,
)
from app.schemas.backlog import (
    BacklogAnalysisInputRequest,
    BacklogAnalysisInputResult,
    BacklogIssueBundle,
)
from app.services.fix_artifact_store import ArtifactStoreError


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/backlog", tags=["Backlog"])


def get_backlog_service() -> BacklogIntegrationService:
    return BacklogIntegrationService(settings)


def _raise_backlog_error(exc: Exception) -> None:
    if isinstance(exc, BacklogConfigurationError):
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if isinstance(exc, BacklogInputError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, BacklogDuplicateError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, InputError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, BacklogAPIError):
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if isinstance(exc, ArtifactStoreError):
        logger.error("Backlog integration artifact access failed")
        raise HTTPException(
            status_code=500, detail="Backlog processing state is unavailable"
        ) from exc
    raise exc


@router.get("/issues/{issue_id_or_key}", response_model=BacklogIssueBundle)
async def get_backlog_issue(
    issue_id_or_key: str,
    service: Annotated[
        BacklogIntegrationService, Depends(get_backlog_service)
    ],
) -> BacklogIssueBundle:
    try:
        return await run_in_threadpool(service.get_issue, issue_id_or_key)
    except (
        BacklogAPIError,
        BacklogConfigurationError,
        BacklogInputError,
    ) as exc:
        _raise_backlog_error(exc)


@router.post(
    "/issues/{issue_id_or_key}/analysis-input",
    response_model=BacklogAnalysisInputResult,
)
async def prepare_backlog_analysis_input(
    issue_id_or_key: str,
    request: BacklogAnalysisInputRequest,
    service: Annotated[
        BacklogIntegrationService, Depends(get_backlog_service)
    ],
) -> BacklogAnalysisInputResult:
    try:
        return await run_in_threadpool(
            service.prepare_analysis_input,
            issue_id_or_key,
            request.repo_path,
        )
    except (
        BacklogAPIError,
        BacklogConfigurationError,
        BacklogDuplicateError,
        BacklogInputError,
        ArtifactStoreError,
        InputError,
    ) as exc:
        _raise_backlog_error(exc)


@router.get("/issues/{issue_id_or_key}/attachments/{attachment_id}")
async def download_backlog_attachment(
    issue_id_or_key: str,
    attachment_id: int,
    service: Annotated[
        BacklogIntegrationService, Depends(get_backlog_service)
    ],
) -> Response:
    try:
        content, _ = await run_in_threadpool(
            service.download_attachment, issue_id_or_key, attachment_id
        )
    except (
        BacklogAPIError,
        BacklogConfigurationError,
        BacklogInputError,
    ) as exc:
        _raise_backlog_error(exc)
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition":
                f'attachment; filename="backlog-attachment-{attachment_id}"',
            "X-Content-Type-Options": "nosniff",
        },
    )
