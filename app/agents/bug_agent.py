from pathlib import Path

from app.agents.prompts import build_bug_prompt, build_video_prompt
from app.config import Settings, settings
from app.errors import ProviderError
from app.schemas.bug_report import BugAnalysisReport, RepositoryContext, VideoAnalysis
from app.services.llm_service import AnalysisLLM, LiteLLMService
from app.services.repository_service import analyze_repository, validate_source_folder
from app.services.video_service import extract_video_frames


def validate_code_references(report: BugAnalysisReport, repository: RepositoryContext) -> None:
    sources = {source.path: source for source in repository.files}
    if report.framework != repository.framework:
        raise ProviderError("LLM returned a framework inconsistent with repository metadata")
    for reference in report.relevant_files:
        source = sources.get(reference.file_path)
        if (
            source is None or reference.start_line < source.start_line
            or reference.end_line > source.end_line
            or reference.end_line < reference.start_line
        ):
            raise ProviderError("LLM cited a file or line range outside the supplied excerpts")
        lines = source.content.splitlines()
        expected = "\n".join(lines[
            reference.start_line - source.start_line:
            reference.end_line - source.start_line + 1
        ])
        if reference.relevant_code != expected:
            raise ProviderError("LLM code citation does not match the supplied source lines")


def run_bug_analysis(
    title: str, description: str, video_path: Path, repo_path: Path,
    llm: AnalysisLLM | None = None, config: Settings = settings,
) -> BugAnalysisReport:
    repo_path = validate_source_folder(repo_path)
    service = llm if llm is not None else LiteLLMService(config)
    frames = extract_video_frames(video_path, config.max_video_frames, config.max_video_seconds)
    video = service.generate(build_video_prompt(title, description), VideoAnalysis, frames)
    timestamps = {frame.timestamp for frame in frames}
    if any(observation.timestamp not in timestamps for observation in video.observations):
        raise ProviderError("LLM cited a video timestamp not present in the sampled frames")
    repository = analyze_repository(
        repo_path, "\n".join([title, *video.search_terms, description]),
        config.max_source_files, config.max_file_chars,
        config.max_scan_files, config.max_file_bytes,
    )
    report = service.generate(
        build_bug_prompt(title, description, repository, video), BugAnalysisReport, [],
    )
    validate_code_references(report, repository)
    if report.video_observations != video.observations:
        raise ProviderError("LLM changed the supplied video observations")
    report.analysis_limitations = list(dict.fromkeys([
        *repository.limitations, *video.limitations, *report.analysis_limitations,
    ]))
    return report
