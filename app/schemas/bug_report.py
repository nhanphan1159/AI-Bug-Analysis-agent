from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BugAnalysisInput(StrictModel):
    title: str = Field(min_length=1, max_length=500, pattern=r"\S")
    description: str = Field(min_length=1, max_length=20000, pattern=r"\S")
    repo_path: str = Field(min_length=1, max_length=4096)
    business_rule: str | None = Field(default=None, max_length=4000, pattern=r"\S")


class Frame(StrictModel):
    timestamp: float = Field(ge=0, allow_inf_nan=False)
    image_url: str


class VideoObservation(StrictModel):
    timestamp: float = Field(ge=0, allow_inf_nan=False)
    observation: str = Field(min_length=1)


class VideoAnalysis(StrictModel):
    observations: list[VideoObservation] = Field(min_length=1, max_length=48)
    reproduction_steps: list[str] = Field(max_length=30)
    search_terms: list[str] = Field(max_length=20)
    limitations: list[str] = Field(min_length=1, max_length=20)


class SourceSnippet(StrictModel):
    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    content: str


class RepositoryContext(StrictModel):
    framework: Literal["react", "vue", "unknown"]
    files: list[SourceSnippet]
    limitations: list[str]


class RootCause(StrictModel):
    description: str = Field(min_length=1)
    evidence: list[str] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)


class CodeReference(StrictModel):
    file_path: str
    reason: str = Field(min_length=1)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    relevant_code: str = Field(min_length=1)


class BugAnalysisReport(StrictModel):
    business_rule: str | None = Field(default=None, max_length=4000, pattern=r"\S")
    bug_summary: str = Field(min_length=1)
    reproduction_steps: list[str]
    expected_behavior: str = Field(min_length=1)
    actual_behavior: str = Field(min_length=1)
    framework: Literal["react", "vue", "unknown"]
    relevant_files: list[CodeReference]
    root_cause_hypotheses: list[RootCause]
    suggested_solutions: list[str]
    recommended_test_cases: list[str]
    unresolved_questions: list[str]
    overall_confidence: float = Field(ge=0, le=1, allow_inf_nan=False)
    video_observations: list[VideoObservation]
    analysis_limitations: list[str]
