from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from app.schemas.execution_target import (
    ExecutionTargetRequest,
    ExecutionTargetResponse,
)
from app.services.execution_target_service import (
    ExecutionTargetError,
    ExecutionTargetService,
)


router = APIRouter(prefix="/api/fixes/execution-targets", tags=["Fixes"])


def get_execution_target_service() -> ExecutionTargetService:
    return ExecutionTargetService()


@router.post("/inspect", response_model=ExecutionTargetResponse)
async def inspect_execution_target(
    request: ExecutionTargetRequest,
    service: Annotated[
        ExecutionTargetService, Depends(get_execution_target_service)
    ],
) -> ExecutionTargetResponse:
    if request.mode != "direct_branch":
        raise HTTPException(
            status_code=400,
            detail="This endpoint inspects direct_branch targets only; use the existing worktree endpoints for worktree mode.",
        )
    try:
        return await run_in_threadpool(
            service.inspect_direct_branch,
            request.bug_id,
            request.repo_path,
        )
    except ExecutionTargetError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
