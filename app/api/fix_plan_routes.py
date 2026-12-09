import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from app.agents.fix_planning_agent import FixPlanningAgent
from app.config import settings
from app.errors import InputError, ProviderError
from app.schemas.fix_plan import FixPlan, FixPlanRequest, FixPlanResponse
from app.schemas.phase3 import BusinessRuleInputRequest
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.git_service import GitCommandError, GitUnavailableError
from app.services.worktree_service import (
    WorktreeConflictError,
    WorktreeInputError,
    WorktreeNotFoundError,
    WorktreeOperationError,
)
from app.services.fix_plan_workflow import (
    FixPlanWorkflowError,
    FixPlanWorkflowService,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/fixes/plans", tags=["Fixes"])


def get_fix_planning_agent() -> FixPlanningAgent:
    return FixPlanningAgent(settings)


def get_fix_plan_workflow_service() -> FixPlanWorkflowService:
    return FixPlanWorkflowService(settings)


@router.post("", response_model=FixPlanResponse)
async def create_fix_plan(
    request: FixPlanRequest,
    agent: Annotated[FixPlanningAgent, Depends(get_fix_planning_agent)],
) -> FixPlanResponse:
    try:
        plan, artifact_path = await run_in_threadpool(
            agent.create_fix_plan,
            request.bug_id,
            request.worktree_path,
            request.root_cause_report,
        )
    except (InputError, WorktreeInputError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except WorktreeNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorktreeConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GitUnavailableError as exc:
        logger.error("Git is unavailable for fix planning")
        raise HTTPException(status_code=503, detail="Git is unavailable") from exc
    except GitCommandError as exc:
        logger.error("Git inspection failed during fix planning")
        raise HTTPException(status_code=500, detail="Worktree inspection failed") from exc
    except WorktreeOperationError as exc:
        logger.error("Worktree inspection failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Worktree inspection failed") from exc
    except ProviderError as exc:
        logger.warning("Fix plan generation or evidence validation failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except OSError as exc:
        logger.error("Fix plan artifact I/O failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Fix plan could not be saved") from exc
    except ValidationError as exc:
        logger.error("Fix plan data failed schema validation")
        raise HTTPException(status_code=500, detail="Fix plan artifact is invalid") from exc
    return FixPlanResponse(
        bug_id=request.bug_id,
        status="success",
        fix_plan=plan,
        artifact_path=str(artifact_path),
    )


@router.get("/{bug_id}/latest", response_model=FixPlan)
async def get_latest_fix_plan(bug_id: str) -> FixPlan:
    try:
        store = FixArtifactStore(settings.workspace_dir)
        path = store.latest_plan_path(bug_id)
        return FixPlan.model_validate(store.read_json(path))
    except ArtifactStoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        logger.error("Latest fix plan failed schema validation")
        raise HTTPException(status_code=500, detail="Fix plan artifact is invalid") from exc


@router.get("/{bug_id}/{plan_id}", response_model=FixPlan)
async def get_fix_plan(bug_id: str, plan_id: str) -> FixPlan:
    try:
        store = FixArtifactStore(settings.workspace_dir)
        path = store.plan_path(bug_id, plan_id)
        return FixPlan.model_validate(store.read_json(path))
    except ArtifactStoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        logger.error("Fix plan failed schema validation")
        raise HTTPException(status_code=500, detail="Fix plan artifact is invalid") from exc


@router.post("/{bug_id}/{plan_id}/business-rule", response_model=FixPlan)
async def provide_business_rule(
    bug_id: str,
    plan_id: str,
    request: BusinessRuleInputRequest,
    service: Annotated[
        FixPlanWorkflowService, Depends(get_fix_plan_workflow_service)
    ],
) -> FixPlan:
    try:
        return await run_in_threadpool(
            service.provide_business_rule,
            bug_id,
            plan_id,
            request,
        )
    except FixPlanWorkflowError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorktreeNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (WorktreeInputError, WorktreeConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except WorktreeOperationError as exc:
        logger.error("Business rule worktree inspection failed")
        raise HTTPException(status_code=500, detail="Worktree inspection failed") from exc
    except GitUnavailableError as exc:
        logger.error("Git is unavailable for business rule validation")
        raise HTTPException(status_code=503, detail="Git is unavailable") from exc
    except GitCommandError as exc:
        logger.error("Git inspection failed during business rule validation")
        raise HTTPException(status_code=500, detail="Worktree inspection failed") from exc
    except ArtifactStoreError as exc:
        logger.error("Business rule artifact persistence failed")
        raise HTTPException(status_code=500, detail="Fix plan could not be saved") from exc
    except ValidationError as exc:
        logger.error("Business rule plan failed schema validation")
        raise HTTPException(status_code=500, detail="Fix plan artifact is invalid") from exc
