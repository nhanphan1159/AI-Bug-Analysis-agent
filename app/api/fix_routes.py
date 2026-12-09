import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.schemas.worktree import (
    WorktreeCleanupRequest,
    WorktreeCleanupResponse,
    WorktreeCreateRequest,
    WorktreeResponse,
)
from app.services.git_service import GitCommandError, GitUnavailableError
from app.services.worktree_service import (
    WorktreeConflictError,
    WorktreeInputError,
    WorktreeOperationError,
    WorktreeService,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/fixes/worktrees", tags=["Fixes"])


def get_worktree_service() -> WorktreeService:
    return WorktreeService(settings.worktree_root)


@router.post("", response_model=WorktreeResponse, status_code=status.HTTP_201_CREATED)
async def create_worktree(
    request: WorktreeCreateRequest,
    service: Annotated[WorktreeService, Depends(get_worktree_service)],
) -> WorktreeResponse:
    try:
        result = await run_in_threadpool(
            service.create_worktree,
            bug_id=request.bug_id,
            repo_path=request.repo_path,
            branch_name=request.branch_name,
            base_ref=request.base_ref,
        )
    except WorktreeInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except WorktreeConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GitCommandError as exc:
        logger.error("Git worktree creation command failed")
        raise HTTPException(
            status_code=500, detail="Worktree creation failed"
        ) from exc
    except GitUnavailableError as exc:
        logger.error("Git is unavailable for worktree operation")
        raise HTTPException(status_code=503, detail="Git is unavailable") from exc
    except WorktreeOperationError as exc:
        logger.error("Worktree creation failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=500, detail="Worktree creation failed"
        ) from exc
    return WorktreeResponse(**result)


@router.delete("", response_model=WorktreeCleanupResponse)
async def cleanup_worktree(
    request: WorktreeCleanupRequest,
    service: Annotated[WorktreeService, Depends(get_worktree_service)],
) -> WorktreeCleanupResponse:
    try:
        result = await run_in_threadpool(
            service.cleanup_worktree,
            repo_path=request.repo_path,
            worktree_path=request.worktree_path,
            force=request.force,
        )
    except WorktreeInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except WorktreeConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GitCommandError as exc:
        logger.error("Git worktree cleanup command failed")
        raise HTTPException(
            status_code=500, detail="Worktree cleanup failed"
        ) from exc
    except GitUnavailableError as exc:
        logger.error("Git is unavailable for worktree operation")
        raise HTTPException(status_code=503, detail="Git is unavailable") from exc
    except WorktreeOperationError as exc:
        logger.error("Worktree cleanup failed (%s)", type(exc).__name__)
        raise HTTPException(
            status_code=500, detail="Worktree cleanup failed"
        ) from exc
    return WorktreeCleanupResponse(**result)
