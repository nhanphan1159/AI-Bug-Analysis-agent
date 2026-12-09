from typing import Literal

from pydantic import Field

from app.schemas.bug_report import BugAnalysisReport, SourceSnippet, StrictModel


class CodeLocation(StrictModel):
    file_path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)


class RepositoryStatistics(StrictModel):
    files_discovered: int = Field(default=0, ge=0)
    files_scanned: int = Field(ge=0)
    source_files: int = Field(ge=0)
    files_parsed: int = Field(default=0, ge=0)
    config_files: int = Field(ge=0)
    files_skipped_large: int = Field(ge=0)
    files_skipped_binary: int = Field(ge=0)
    parse_errors: int = Field(ge=0)


class SkippedFile(StrictModel):
    file_path: str
    reason: str


class RepositoryScan(StrictModel):
    repository_path: str
    framework: Literal["react", "vue", "mixed", "unknown"]
    vue_version: Literal["2", "3"] | None = None
    languages: list[str]
    source_files: list[str]
    config_files: list[str]
    directory_structure: dict[str, list[str]]
    statistics: RepositoryStatistics
    limitations: list[str]
    skipped_files: list[SkippedFile] = Field(default_factory=list)


class CodeSymbol(CodeLocation):
    name: str
    kind: Literal[
        "component", "function", "class", "method", "hook", "composable", "type"
    ]
    exported: bool = False
    props: list[str] = Field(default_factory=list)
    emits: list[str] = Field(default_factory=list)
    hooks: list[str] = Field(default_factory=list)


class ComponentDependency(StrictModel):
    parent_component: str | None = None
    parent_file: str
    child_component: str
    child_file: str
    location: CodeLocation
    relationship_type: Literal["component_renders", "entrypoint_renders"] = "component_renders"
    passed_props: list[str] = Field(default_factory=list)
    passed_callbacks: list[str] = Field(default_factory=list)


class ApiFlow(StrictModel):
    library: str
    method: str | None = None
    endpoint: str | None = None
    caller: str | None = None
    response_variable: str | None = None
    request_parameters: list[str] = Field(default_factory=list)
    location: CodeLocation
    evidence: Literal["static_call", "inferred_endpoint"]


class StateFinding(StrictModel):
    library: str
    pattern: str
    state_name: str | None = None
    updater: str | None = None
    caller: str | None = None
    location: CodeLocation
    evidence: Literal["static_declaration", "static_call"]


class CodeSearchResult(StrictModel):
    file_path: str
    symbol_name: str
    symbol_kind: str
    relevance_score: float = Field(ge=0, allow_inf_nan=False)
    relevance_reasons: list[str]
    location: CodeLocation
    snippet: str


class SourceEvidence(StrictModel):
    evidence_id: str
    file_path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    symbol: str | None = None
    evidence_type: str
    finding_status: Literal["confirmed", "inferred"]
    statement: str
    code: str


class StateDeclarationDetail(StrictModel):
    state_name: str
    setter: str | None = None
    library: str
    initial_value: str | None = None
    owner_component: str | None = None
    location: CodeLocation
    evidence_id: str


class StateUpdateDetail(StrictModel):
    state_name: str
    setter: str
    updater: str | None = None
    value_expression: str | None = None
    reads_state: list[str] = Field(default_factory=list)
    location: CodeLocation
    evidence_id: str


class HookDependencyDetail(StrictModel):
    hook_name: str
    derived_variable: str | None = None
    dependencies: list[str] = Field(default_factory=list)
    caller: str | None = None
    location: CodeLocation
    evidence_id: str


class StateUseDetail(StrictModel):
    state_name: str
    owner_component: str | None = None
    consumer_component: str | None = None
    use_kind: Literal["render", "prop", "hook_dependency"]
    target_component: str | None = None
    prop_name: str | None = None
    location: CodeLocation
    evidence_id: str


class EventHandlerDetail(StrictModel):
    event_name: str
    handler: str
    component: str | None = None
    location: CodeLocation
    evidence_id: str


class ReactComponentDetail(StrictModel):
    name: str
    file_path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    exported: bool
    props: list[str] = Field(default_factory=list)
    imports: list[str] = Field(default_factory=list)
    state_variables: list[str] = Field(default_factory=list)
    rendered_state: list[str] = Field(default_factory=list)


class ReactAnalysis(StrictModel):
    components: list[ReactComponentDetail] = Field(default_factory=list)
    component_dependencies: list[ComponentDependency] = Field(default_factory=list)
    custom_hooks: list[CodeSymbol] = Field(default_factory=list)
    event_handlers: list[EventHandlerDetail] = Field(default_factory=list)
    state_prop_bindings: list[StateUseDetail] = Field(default_factory=list)


class StateAnalysis(StrictModel):
    declarations: list[StateDeclarationDetail] = Field(default_factory=list)
    updates: list[StateUpdateDetail] = Field(default_factory=list)
    hook_dependencies: list[HookDependencyDetail] = Field(default_factory=list)
    consumers: list[StateUseDetail] = Field(default_factory=list)


class DataFlowStep(StrictModel):
    source: str
    target: str
    relationship: str
    detail: str
    location: CodeLocation
    evidence_id: str


class DataFlowGap(StrictModel):
    source: str
    target: str
    finding_status: Literal["inferred", "not_observed"]
    reason: str
    evidence_ids: list[str] = Field(default_factory=list)
    scanned_files: list[str] = Field(default_factory=list)


class VideoCodeCorrelation(StrictModel):
    timestamp: float = Field(ge=0, allow_inf_nan=False)
    observation: str
    state_variables: list[str] = Field(default_factory=list)
    related_symbols: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    correlation_status: Literal["correlated", "observation_only"]
    caveat: str


class DataFlowAnalysis(StrictModel):
    steps: list[DataFlowStep] = Field(default_factory=list)
    gaps: list[DataFlowGap] = Field(default_factory=list)
    video_correlations: list[VideoCodeCorrelation] = Field(default_factory=list)
    input_controls_found: bool = False
    input_control_locations: list[CodeLocation] = Field(default_factory=list)


class RootCauseAssessment(StrictModel):
    hypothesis: str
    finding_status: Literal["supported", "inferred", "contradicted", "unverified"]
    confidence_level: Literal["high", "medium", "low"]
    confidence_justification: str
    evidence_ids: list[str] = Field(default_factory=list)


class AnalysisMetadata(StrictModel):
    files_discovered: int = Field(ge=0)
    files_parsed_successfully: int = Field(ge=0)
    files_with_parse_errors: int = Field(ge=0)
    scanned_files: list[str] = Field(default_factory=list)
    parse_error_files: list[str] = Field(default_factory=list)
    skipped_files: list[SkippedFile] = Field(default_factory=list)
    parser_names: list[str] = Field(default_factory=list)
    unsupported_syntax: list[str] = Field(default_factory=list)
    missing_source_evidence: list[str] = Field(default_factory=list)
    coverage_notes: list[str] = Field(default_factory=list)


class ContextPackage(StrictModel):
    included_file_paths: list[str] = Field(default_factory=list)
    context_characters: int = Field(ge=0)
    max_context_characters: int = Field(ge=0)
    truncated: bool = False


class RepositoryIntelligence(StrictModel):
    scan: RepositoryScan
    symbols: list[CodeSymbol]
    component_dependencies: list[ComponentDependency]
    api_flows: list[ApiFlow]
    state_findings: list[StateFinding]
    search_results: list[CodeSearchResult]
    react_analysis: ReactAnalysis = Field(default_factory=ReactAnalysis)
    state_analysis: StateAnalysis = Field(default_factory=StateAnalysis)
    data_flow: DataFlowAnalysis = Field(default_factory=DataFlowAnalysis)
    source_evidence: list[SourceEvidence] = Field(default_factory=list)
    root_cause_assessments: list[RootCauseAssessment] = Field(default_factory=list)
    missing_source_evidence: list[str] = Field(default_factory=list)
    analysis_metadata: AnalysisMetadata | None = None
    context_package: ContextPackage | None = None
    context_characters: int = Field(ge=0)
    limitations: list[str]


class BugAnalysisReportV2(BugAnalysisReport):
    repository_intelligence: RepositoryIntelligence
