from pathlib import Path

from app.agents.prompts import build_bug_prompt, build_video_prompt
from app.config import Settings, settings
from app.errors import ProviderError
from app.schemas.bug_report import BugAnalysisReport, RepositoryContext, VideoAnalysis
from app.schemas.code_intelligence import BugAnalysisReportV2
from app.services.code_intelligence import analyze_codebase
from app.services.context_builder import (
    assess_root_causes,
    build_context,
    build_enhanced_report_prompt,
)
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
    business_rule: str | None = None,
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
        build_bug_prompt(title, description, repository, video, business_rule),
        BugAnalysisReport, [],
    )
    report.business_rule = business_rule
    validate_code_references(report, repository)
    if report.video_observations != video.observations:
        raise ProviderError("LLM changed the supplied video observations")
    report.analysis_limitations = list(dict.fromkeys([
        *repository.limitations, *video.limitations, *report.analysis_limitations,
    ]))
    return report


def run_bug_analysis_v2(
    title: str, description: str, video_path: Path, repo_path: Path,
    llm: AnalysisLLM | None = None, config: Settings = settings,
    business_rule: str | None = None,
) -> BugAnalysisReportV2:
    report = run_bug_analysis(
        title, description, video_path, repo_path, llm=llm, config=config,
        business_rule=business_rule,
    )
    return enrich_bug_analysis_report(
        report, title, description, repo_path, llm=llm, config=config
    )


def enrich_bug_analysis_report(
    report: BugAnalysisReport,
    title: str,
    description: str,
    repo_path: Path,
    llm: AnalysisLLM | None = None,
    config: Settings = settings,
) -> BugAnalysisReportV2:
    service = llm if llm is not None else LiteLLMService(config)
    query = "\n".join([
        title,
        description,
        report.bug_summary,
        report.expected_behavior,
        report.actual_behavior,
        *(hypothesis.description for hypothesis in report.root_cause_hypotheses),
        *(step for step in report.reproduction_steps),
    ])
    analysis = analyze_codebase(
        repo_path,
        query,
        [reference.file_path for reference in report.relevant_files],
        max_scan_files=config.max_scan_files,
        max_file_bytes=config.max_file_bytes,
        max_snippet_chars=config.max_file_chars,
        max_results=config.max_source_files,
    )
    built = build_context(report, analysis, config.max_context_chars)
    intelligence = built.intelligence
    if built.source_context.files:
        enhanced = service.generate(
            build_enhanced_report_prompt(built.prompt_context),
            BugAnalysisReport,
            [],
        )
        validate_code_references(enhanced, built.source_context)
        # The bounded repository context may omit or shorten observations to fit
        # the prompt budget. Preserve the validated Phase 1 observations verbatim;
        # run_bug_analysis remains responsible for validating them against video input.
        enhanced.video_observations = report.video_observations
        enhanced.business_rule = report.business_rule
        enhanced.analysis_limitations = list(dict.fromkeys([
            *enhanced.analysis_limitations, *analysis.limitations,
        ]))
        report = enhanced
        intelligence = intelligence.model_copy(update={
            "root_cause_assessments": assess_root_causes(
                report, analysis, intelligence.source_evidence,
            ),
        })
    result = BugAnalysisReportV2.model_validate({
        **report.model_dump(),
        "repository_intelligence": intelligence.model_dump(),
    })
    return result
