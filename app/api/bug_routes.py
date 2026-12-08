import logging
import tempfile
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from starlette.concurrency import run_in_threadpool

from app.agents.bug_agent import run_bug_analysis
from app.config import settings
from app.errors import InputError, MediaToolError, ProviderError
from app.schemas.bug_report import BugAnalysisReport
from app.services.llm_service import AnalysisLLM, LiteLLMService
from app.services.repository_service import validate_source_folder


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/bugs", tags=["Bugs"])
MAX_VIDEO_SIZE = 100 * 1024 * 1024


def get_llm() -> AnalysisLLM:
    return LiteLLMService(settings)


@router.post("/analyze", response_model=BugAnalysisReport)
async def analyze_bug(
    title: Annotated[str, Form(min_length=1, max_length=500, pattern=r"\S")],
    description: Annotated[str, Form(min_length=1, max_length=20000, pattern=r"\S")],
    repo_path: Annotated[str, Form(min_length=1, max_length=4096)],
    video: Annotated[UploadFile, File()],
    llm: Annotated[AnalysisLLM, Depends(get_llm)],
) -> BugAnalysisReport:
    try:
        if not video.filename or Path(video.filename).suffix.lower() != ".mp4":
            raise InputError("Only MP4 files are supported")
        repository_path = await run_in_threadpool(validate_source_folder, Path(repo_path))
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
                run_bug_analysis, title=title, description=description,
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
