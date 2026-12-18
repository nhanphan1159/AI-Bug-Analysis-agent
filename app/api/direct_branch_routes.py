import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.schemas.direct_branch import (
    DirectBranchSessionCreateRequest,
    DirectBranchSessionResponse,
)
from app.services.direct_branch_service import (
    DirectBranchError,
    DirectBranchService,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/fixes/execution-targets", tags=["Fixes"])


def get_direct_branch_service() -> DirectBranchService:
    return DirectBranchService(settings.workspace_dir)


@router.post(
    "/direct-branch",
    response_model=DirectBranchSessionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_direct_branch_session(
    request: DirectBranchSessionCreateRequest,
    service: Annotated[
        DirectBranchService, Depends(get_direct_branch_service)
    ],
) -> DirectBranchSessionResponse:
    try:
        result = await run_in_threadpool(
            service.create_session,
            request.bug_id,
            request.repository_path,
        )
    except DirectBranchError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return DirectBranchSessionResponse(**result)


@router.get(
    "/direct-branch/{session_id}",
    response_model=DirectBranchSessionResponse,
)
async def get_direct_branch_session(
    session_id: str,
    service: Annotated[
        DirectBranchService, Depends(get_direct_branch_service)
    ],
) -> DirectBranchSessionResponse:
    try:
        result = await run_in_threadpool(service.verify_session, session_id)
    except DirectBranchError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return DirectBranchSessionResponse(**result)
