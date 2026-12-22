from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from app.api.auth import require_workflow_operator
from app.schemas.execution_target import (
    ExecutionTargetRequest,
    ExecutionTargetResponse,
)
from app.services.execution_target_service import (
    ExecutionTargetError,
    ExecutionTargetService,
)
from app.services.git_service import (
    GitTimeoutError,
    GitUnavailableError,
    InvalidGitRepositoryError,
)


router = APIRouter(prefix="/api/fixes/execution-targets", tags=["Fixes"])


def get_execution_target_service() -> ExecutionTargetService:
    return ExecutionTargetService()


@router.post(
    "/inspect",
    response_model=ExecutionTargetResponse,
    dependencies=[Depends(require_workflow_operator)],
)
async def inspect_execution_target(
    request: ExecutionTargetRequest,
    service: Annotated[
        ExecutionTargetService, Depends(get_execution_target_service)
    ],
) -> ExecutionTargetResponse:
    try:
        return await run_in_threadpool(
            service.inspect_direct_branch,
            request.bug_id,
            request.repo_path,
        )
    except InvalidGitRepositoryError as exc:
        raise HTTPException(status_code=400, detail="Invalid or disallowed repository") from exc
    except ExecutionTargetError as exc:
        raise HTTPException(status_code=409, detail="Repository state is not safe") from exc
    except GitUnavailableError as exc:
        raise HTTPException(status_code=503, detail="Git is unavailable") from exc
    except GitTimeoutError as exc:
        raise HTTPException(status_code=504, detail="Git operation timed out") from exc
