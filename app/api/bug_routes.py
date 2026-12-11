import logging
import re
import tempfile
from pathlib import Path
from typing import Annotated, Callable
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from app.agents.bug_agent import run_bug_analysis, run_bug_analysis_v2
from app.agents.code_modification_agent import (
    CodeModificationAgent,
    CodeModificationError,
)
from app.agents.fix_planning_agent import FixPlanningAgent
from app.agents.testing_agent import TestingAgent, TestRunnerError
from app.config import settings
from app.errors import InputError, MediaToolError, ProviderError
from app.schemas.bug_proposal import (
    AppliedCodeChanges,
    BugAnalysisProposalResponse,
    HumanReview,
)
from app.schemas.bug_report import BugAnalysisInput, BugAnalysisReport
from app.schemas.code_intelligence import BugAnalysisReportV2
from app.schemas.phase3 import BusinessRuleInputRequest
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.fix_plan_workflow import (
    FixPlanWorkflowError,
    FixPlanWorkflowService,
)
from app.services.git_service import (
    GitCommandError,
    GitError,
    GitUnavailableError,
    InvalidGitRepositoryError,
)
from app.services.llm_service import AnalysisLLM, LiteLLMService
from app.services.repository_service import validate_source_folder
from app.services.worktree_service import (
    WorktreeConflictError,
    WorktreeError,
    WorktreeInputError,
    WorktreeNotFoundError,
    WorktreeOperationError,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/bugs", tags=["Bugs"])
v2_router = APIRouter(prefix="/api/v2/bugs", tags=["Bugs v2"])
MAX_VIDEO_SIZE = 100 * 1024 * 1024


def get_llm() -> AnalysisLLM:
    return LiteLLMService(settings)


def get_fix_planning_agent(
    llm: Annotated[AnalysisLLM, Depends(get_llm)],
) -> FixPlanningAgent:
    return FixPlanningAgent(settings, llm=llm)


def get_testing_agent(
    planner: Annotated[FixPlanningAgent, Depends(get_fix_planning_agent)],
) -> TestingAgent:
    return TestingAgent(settings, worktrees=planner.worktrees)


def get_code_preview_agent(
    llm: Annotated[AnalysisLLM, Depends(get_llm)],
    planner: Annotated[FixPlanningAgent, Depends(get_fix_planning_agent)],
) -> CodeModificationAgent:
    return CodeModificationAgent(settings, llm=llm, worktrees=planner.worktrees)


def get_plan_workflow(
    planner: Annotated[FixPlanningAgent, Depends(get_fix_planning_agent)],
) -> FixPlanWorkflowService:
    return FixPlanWorkflowService(settings, planner.worktrees)


async def _analyze_upload(
    title: str,
    description: str,
    repo_path: str,
    video: UploadFile,
    llm: AnalysisLLM,
    analyzer: Callable[..., BaseModel],
) -> BaseModel:
    try:
        bug_input = BugAnalysisInput(
            title=title,
            description=description,
            repo_path=repo_path,
        )
        if not video.filename or Path(video.filename).suffix.lower() != ".mp4":
            raise InputError("Only MP4 files are supported")
        repository_path = await run_in_threadpool(
            validate_source_folder, Path(bug_input.repo_path)
        )
        upload_dir = settings.workspace_dir / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="analysis-", dir=upload_dir) as temporary:
            video_path = Path(temporary) / "recording.mp4"
            size = 0
            with video_path.open("wb") as output:
                while chunk := await video.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_VIDEO_SIZE:
                        raise HTTPException(status_code=413, detail="Video exceeds 100 MB limit")
                    output.write(chunk)
            if not size:
                raise InputError("Empty video file")
            return await run_in_threadpool(
                analyzer, title=bug_input.title, description=bug_input.description,
                video_path=video_path, repo_path=repository_path, llm=llm,
            )
    except InputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except MediaToolError as exc:
        logger.error("Media tools unavailable")
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ProviderError as exc:
        logger.warning("Bug analysis provider or evidence validation failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except OSError as exc:
        logger.error("Local analysis I/O failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Local file processing failed") from exc
    finally:
        await video.close()


@router.post("/analyze", response_model=BugAnalysisProposalResponse)
async def analyze_bug(
    title: Annotated[str, Form(min_length=1, max_length=500, pattern=r"\S")],
    description: Annotated[str, Form(min_length=1, max_length=20000, pattern=r"\S")],
    repo_path: Annotated[str, Form(min_length=1, max_length=4096)],
    video: Annotated[UploadFile, File()],
    llm: Annotated[AnalysisLLM, Depends(get_llm)],
    planner: Annotated[FixPlanningAgent, Depends(get_fix_planning_agent)],
    code_agent: Annotated[CodeModificationAgent, Depends(get_code_preview_agent)],
    plan_workflow: Annotated[FixPlanWorkflowService, Depends(get_plan_workflow)],
    tester: Annotated[TestingAgent, Depends(get_testing_agent)],
    business_rule: Annotated[
        str | None, Form(max_length=4000, pattern=r"\S")
    ] = None,
) -> BugAnalysisProposalResponse:
    try:
        repository = await run_in_threadpool(
            planner.worktrees.git.validate_repository, Path(repo_path)
        )
        repository_status = await run_in_threadpool(
            planner.worktrees.git.get_worktree_status, repository
        )
    except InvalidGitRepositoryError as exc:
        await video.close()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except GitUnavailableError as exc:
        await video.close()
        logger.error("Git is unavailable for analysis proposal")
        raise HTTPException(status_code=503, detail="Git is unavailable") from exc
    except GitError as exc:
        await video.close()
        logger.error("Repository validation failed before analysis")
        raise HTTPException(
            status_code=500, detail="Repository validation failed"
        ) from exc
    if repository_status:
        await video.close()
        raise HTTPException(
            status_code=409,
            detail="Repository has uncommitted changes",
        )

    analysis_result = await _analyze_upload(
        title, description, str(repository), video, llm, run_bug_analysis
    )
    analysis = BugAnalysisReport.model_validate(
        analysis_result.model_dump(mode="python")
    )
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")
    bug_id = f"{(slug[:70].rstrip('-') or 'bug')}-{uuid4().hex[:8]}"

    try:
        worktree = await run_in_threadpool(
            planner.worktrees.create_worktree,
            bug_id,
            repository,
            base_ref="HEAD",
        )
    except WorktreeInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except WorktreeConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GitUnavailableError as exc:
        logger.error("Git is unavailable for analysis proposal worktree")
        raise HTTPException(status_code=503, detail="Git is unavailable") from exc
    except (GitCommandError, WorktreeOperationError) as exc:
        logger.error("Proposal worktree creation failed")
        raise HTTPException(
            status_code=500, detail="Proposal worktree creation failed"
        ) from exc

    try:
        plan, artifact_path = await run_in_threadpool(
            planner.create_fix_plan,
            bug_id,
            worktree["worktree_path"],
            analysis,
        )
        question = (
            plan.business_rule_validation.clarification_question
            or "Provide the confirmed business rule as the business_rule form field."
        )
        code_changes = AppliedCodeChanges(
            status="needs_input",
            summary="No code was changed because a confirmed business rule is required.",
            note=question,
        )
        test_report = None
        if business_rule and (
            plan.status == "needs_input"
            or plan.business_rule_validation.status == "needs_input"
        ):
            plan = await run_in_threadpool(
                plan_workflow.provide_business_rule,
                bug_id,
                plan.plan_id,
                BusinessRuleInputRequest(
                    rule=business_rule,
                    reviewer="analyze-request",
                    test_only=False,
                ),
            )
            artifact_path = FixArtifactStore(settings.workspace_dir).latest_plan_path(
                bug_id
            )
        if plan.business_rule_validation.status == "verified":
            if plan.status == "awaiting_human_review":
                change = await run_in_threadpool(
                    code_agent.modify,
                    bug_id,
                    plan.plan_id,
                    worktree["worktree_path"],
                    False,
                )
                code_changes = AppliedCodeChanges(
                    status="applied",
                    applied_in_worktree=True,
                    code_change_id=change.code_change_id,
                    summary=change.summary,
                    changed_files=[item.file_path for item in change.changed_files],
                    diff=change.diff,
                    diff_sha256=change.diff_sha256,
                    note="Applied only in the isolated worktree; the source repository is unchanged.",
                )
                test_report = await run_in_threadpool(
                    tester.run,
                    bug_id,
                    plan.plan_id,
                    worktree["worktree_path"],
                    False,
                )
            else:
                code_changes = AppliedCodeChanges(
                    status="not_applied",
                    summary="The root cause is not confirmed with high confidence, so no code was changed.",
                    note="Review the fix plan uncertainties before continuing.",
                )
        if code_changes.status == "applied" and test_report is not None:
            passed = test_report.overall_status == "passed"
            human_review = HumanReview(
                status="awaiting_final_approval" if passed else "blocked",
                worktree_path=worktree["worktree_path"],
                diff_sha256=code_changes.diff_sha256,
                next_step=(
                    "Review diff and test results, then POST /api/fixes/approvals "
                    "(stage=final) with this diff_sha256 to approve."
                    if passed
                    else "Tests did not pass; request changes or fix before approval."
                ),
            )
        else:
            human_review = HumanReview(
                status=(
                    "needs_input" if code_changes.status == "needs_input" else "not_ready"
                ),
                worktree_path=worktree["worktree_path"],
                next_step=code_changes.note or code_changes.summary,
            )
    except (
        FixPlanWorkflowError,
        CodeModificationError,
        TestRunnerError,
        InputError,
        WorktreeError,
        GitError,
        ProviderError,
        ArtifactStoreError,
        OSError,
        ValidationError,
    ) as exc:
        try:
            await run_in_threadpool(
                planner.worktrees.cleanup_worktree,
                repository,
                worktree["worktree_path"],
            )
        except (WorktreeError, GitError, OSError) as cleanup_error:
            logger.error(
                "Could not clean failed proposal worktree for %s (%s)",
                bug_id,
                type(cleanup_error).__name__,
            )
        if isinstance(exc, (FixPlanWorkflowError, CodeModificationError, TestRunnerError)):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if isinstance(exc, (InputError, WorktreeInputError)):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if isinstance(exc, WorktreeNotFoundError):
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if isinstance(exc, WorktreeConflictError):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if isinstance(exc, GitUnavailableError):
            logger.error("Git is unavailable during fix planning")
            raise HTTPException(status_code=503, detail="Git is unavailable") from exc
        if isinstance(exc, ProviderError):
            logger.warning("Fix-plan generation failed for bug %s", bug_id)
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if isinstance(exc, WorktreeError):
            logger.error("Proposal worktree validation failed for %s", bug_id)
            raise HTTPException(
                status_code=409, detail="Proposal worktree validation failed"
            ) from exc
        if isinstance(exc, GitError):
            logger.error("Git validation failed during proposal planning")
            raise HTTPException(
                status_code=500, detail="Proposal worktree validation failed"
            ) from exc
        if isinstance(exc, ArtifactStoreError):
            logger.error("Fix-plan artifact could not be saved for %s", bug_id)
            raise HTTPException(
                status_code=500, detail="Fix plan could not be saved"
            ) from exc
        if isinstance(exc, ValidationError):
            logger.error("Generated fix plan failed schema validation")
            raise HTTPException(
                status_code=500, detail="Generated fix plan is invalid"
            ) from exc
        logger.error("Fix-plan generation failed for %s", bug_id)
        raise HTTPException(
            status_code=500, detail="Fix-plan generation failed"
        ) from exc

    return BugAnalysisProposalResponse(
        **analysis.model_dump(mode="python"),
        bug_id=bug_id,
        fix_plan=plan,
        fix_plan_artifact_path=str(artifact_path),
        code_changes=code_changes,
        test_report=test_report,
        human_review=human_review,
        test_cases=list(dict.fromkeys([
            *analysis.recommended_test_cases,
            *(
                f"{item.scenario} Expected: {item.expected_result}"
                for item in plan.test_requirements
            ),
        ])),
        fix_summary=(
            f"{analysis.bug_summary} Plan status: {plan.status}. "
            f"{code_changes.summary}"
        ),
    )


@v2_router.post("/analyze", response_model=BugAnalysisReportV2)
async def analyze_bug_v2(
    title: Annotated[str, Form(min_length=1, max_length=500, pattern=r"\S")],
    description: Annotated[str, Form(min_length=1, max_length=20000, pattern=r"\S")],
    repo_path: Annotated[str, Form(min_length=1, max_length=4096)],
    video: Annotated[UploadFile, File()],
    llm: Annotated[AnalysisLLM, Depends(get_llm)],
) -> BugAnalysisReportV2:
    return await _analyze_upload(
        title, description, repo_path, video, llm, run_bug_analysis_v2
    )
