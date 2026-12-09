import logging
import tempfile
from pathlib import Path
from typing import Annotated, Callable

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.agents.bug_agent import run_bug_analysis, run_bug_analysis_v2
from app.config import settings
from app.errors import InputError, MediaToolError, ProviderError
from app.schemas.bug_report import BugAnalysisInput, BugAnalysisReport
from app.schemas.code_intelligence import BugAnalysisReportV2
from app.services.llm_service import AnalysisLLM, LiteLLMService
from app.services.repository_service import validate_source_folder


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/bugs", tags=["Bugs"])
v2_router = APIRouter(prefix="/api/v2/bugs", tags=["Bugs v2"])
MAX_VIDEO_SIZE = 100 * 1024 * 1024


def get_llm() -> AnalysisLLM:
    return LiteLLMService(settings)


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


@router.post("/analyze", response_model=BugAnalysisReport)
async def analyze_bug(
    title: Annotated[str, Form(min_length=1, max_length=500, pattern=r"\S")],
    description: Annotated[str, Form(min_length=1, max_length=20000, pattern=r"\S")],
    repo_path: Annotated[str, Form(min_length=1, max_length=4096)],
    video: Annotated[UploadFile, File()],
    llm: Annotated[AnalysisLLM, Depends(get_llm)],
) -> BugAnalysisReport:
    return await _analyze_upload(
        title, description, repo_path, video, llm, run_bug_analysis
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
