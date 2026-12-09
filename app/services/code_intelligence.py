import logging
import math
import re
from dataclasses import dataclass
from pathlib import Path

from app.schemas.code_intelligence import (
    ApiFlow,
    CodeLocation,
    CodeSearchResult,
    CodeSymbol,
    ComponentDependency,
    RepositoryScan,
    SkippedFile,
    StateFinding,
)
from app.tools.code_search import search_keywords
from app.services.repository_scanner import SourceDocument, scan_repository
from app.services.semantic_search import EmbeddingSearch
from app.services.tree_sitter_parser import (
    ComponentUse,
    EventHandler,
    HookDependency,
    JSXPropBinding,
    ParsedFile,
    StateDeclaration,
    StateUpdate,
    StateUse,
    parse_source,
)


logger = logging.getLogger(__name__)
SOURCE_SUFFIXES = (".js", ".jsx", ".ts", ".tsx", ".vue")


@dataclass(frozen=True)
class RepositoryAnalysis:
    scan: RepositoryScan
    parsed_files: list[ParsedFile]
    symbols: list[CodeSymbol]
    component_dependencies: list[ComponentDependency]
    api_flows: list[ApiFlow]
    state_findings: list[StateFinding]
    search_results: list[CodeSearchResult]
    source_documents: dict[str, SourceDocument]
    state_declarations: list[StateDeclaration]
    state_updates: list[StateUpdate]
    hook_dependencies: list[HookDependency]
    state_uses: list[StateUse]
    event_handlers: list[EventHandler]
    jsx_prop_bindings: list[JSXPropBinding]
    input_control_locations: list[CodeLocation]
    limitations: list[str]


def _normalize_component(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name).lower()


def _resolve_import(source_path: str, module: str, available: set[str]) -> str | None:
    if not module.startswith("."):
        return None
    base = (Path(source_path).parent / module).as_posix()
    possibilities = [base] if Path(base).suffix else [
        base + suffix for suffix in SOURCE_SUFFIXES
    ] + [f"{base}/index{suffix}" for suffix in SOURCE_SUFFIXES]
    return next((candidate for candidate in possibilities if candidate in available), None)


def _component_graph(
    parsed_files: list[ParsedFile], symbols: list[CodeSymbol]
) -> list[ComponentDependency]:
    available = {parsed.file_path for parsed in parsed_files}
    components_by_path: dict[str, list[CodeSymbol]] = {}
    for symbol in symbols:
        if symbol.kind == "component":
            components_by_path.setdefault(symbol.file_path, []).append(symbol)
    graph = []
    seen = set()
    for parsed in parsed_files:
        imports_by_local = {item.local_name: item for item in parsed.imports}
        for use in parsed.component_uses:
            imported = next(
                (item for name, item in imports_by_local.items()
                 if _normalize_component(name) == _normalize_component(use.component_name)),
                None,
            )
            if imported is None:
                continue
            target = _resolve_import(parsed.file_path, imported.module, available)
            if target is None or target == parsed.file_path:
                continue
            parent = next(
                (symbol.name for symbol in components_by_path.get(parsed.file_path, [])
                 if symbol.start_line <= use.line <= symbol.end_line),
                None,
            )
            child = next(
                (symbol.name for symbol in components_by_path.get(target, [])
                 if _normalize_component(symbol.name) == _normalize_component(imported.local_name)),
                Path(target).stem,
            )
            key = (parsed.file_path, target, use.line, child)
            if key in seen:
                continue
            seen.add(key)
            bindings = [
                binding for binding in parsed.jsx_prop_bindings
                if binding.line == use.line
                and _normalize_component(binding.component_name)
                == _normalize_component(use.component_name)
            ]
            graph.append(ComponentDependency(
                parent_component=parent,
                parent_file=parsed.file_path,
                child_component=child,
                child_file=target,
                relationship_type=(
                    "component_renders" if parent else "entrypoint_renders"
                ),
                passed_props=[
                    binding.prop_name for binding in bindings
                    if not binding.prop_name.lower().startswith("on")
                ],
                passed_callbacks=[
                    binding.prop_name for binding in bindings
                    if binding.prop_name.lower().startswith("on")
                ],
                location=CodeLocation(
                    file_path=use.file_path, start_line=use.line, end_line=use.line
                ),
            ))
    return graph


def _snippet(document: SourceDocument, start_line: int, end_line: int, max_chars: int) -> tuple[int, int, str]:
    lines = document.content.splitlines()
    start = max(1, start_line - 5)
    end = min(len(lines), max(start, end_line + 5))
    while start < start_line and sum(len(line) + 1 for line in lines[start - 1:end]) > max_chars:
        start += 1
    selected = []
    size = 0
    for line in lines[start - 1:end]:
        if size + len(line) + 1 > max_chars:
            break
        selected.append(line)
        size += len(line) + 1
    if not selected and start_line <= len(lines):
        selected = [lines[start_line - 1][:max_chars]]
        start = start_line
    return start, start + len(selected) - 1, "\n".join(selected)


def _search_results(
    query: str,
    relevant_paths: set[str],
    parsed_files: list[ParsedFile],
    documents: dict[str, SourceDocument],
    dependencies: list[ComponentDependency],
    max_chars: int,
    max_results: int,
    embedding_search: EmbeddingSearch | None,
) -> list[CodeSearchResult]:
    terms = search_keywords(query)
    candidates: list[CodeSearchResult] = []
    symbol_docs: list[str] = []
    symbol_by_path = {}
    for parsed in parsed_files:
        symbol_by_path[parsed.file_path] = parsed.symbols
        document = documents[parsed.file_path]
        for symbol in parsed.symbols:
            start, end, snippet = _snippet(
                document, symbol.start_line, symbol.end_line, max_chars
            )
            search_text = f"{symbol.name} {symbol.kind} {parsed.file_path} {snippet}".lower()
            matched = [term for term in terms if term in search_text]
            reasons = []
            score = float(len(matched))
            if matched:
                reasons.append(f"Text matches: {', '.join(matched[:8])}")
            if symbol.file_path in relevant_paths:
                score += 4
                reasons.append("Phase 1 identified this file as relevant")
            name_matches = [term for term in terms if term in symbol.name.lower()]
            if name_matches:
                score += 3 * len(name_matches)
                reasons.append("Relevant symbol name")
            if any(
                flow.location.file_path == symbol.file_path
                and flow.caller == symbol.name for flow in parsed.api_flows
            ):
                score += 1
                reasons.append("Contains a statically identified API call")
            if any(
                state.location.file_path == symbol.file_path
                and state.caller == symbol.name for state in parsed.state_findings
            ):
                score += 1
                reasons.append("Contains a statically identified state operation")
            if not reasons:
                continue
            symbol_docs.append(search_text)
            candidates.append(CodeSearchResult(
                file_path=symbol.file_path,
                symbol_name=symbol.name,
                symbol_kind=symbol.kind,
                relevance_score=score,
                relevance_reasons=reasons,
                location=CodeLocation(
                    file_path=symbol.file_path, start_line=start, end_line=end
                ),
                snippet=snippet,
            ))

    if embedding_search and symbol_docs:
        embedding_scores = embedding_search.scores(query, symbol_docs)
        if len(embedding_scores) != len(symbol_docs) or any(
            not math.isfinite(score) or score < 0 for score in embedding_scores
        ):
            raise ValueError("Embedding scorer must return one finite non-negative score per symbol")
        for result, score in zip(candidates, embedding_scores):
            result.relevance_score += score
            if score:
                result.relevance_reasons.append("Optional embedding similarity")

    candidates.sort(key=lambda result: (
        -result.relevance_score, result.file_path, result.location.start_line
    ))
    initially_selected = {result.file_path for result in candidates[:max_results]}
    selected_keys = {
        (result.file_path, result.symbol_name, result.location.start_line)
        for result in candidates
    }
    expanded_paths = set()
    for edge in dependencies:
        if edge.parent_file in initially_selected and edge.child_file not in initially_selected:
            expanded_paths.add(edge.child_file)
        if edge.child_file in initially_selected and edge.parent_file not in initially_selected:
            expanded_paths.add(edge.parent_file)
    for path in sorted(expanded_paths):
        if path not in documents:
            continue
        symbol = next(iter(symbol_by_path.get(path, [])), None)
        if symbol is None:
            continue
        key = (path, symbol.name, symbol.start_line)
        if key in selected_keys:
            continue
        start, end, snippet = _snippet(
            documents[path], symbol.start_line, symbol.end_line, max_chars
        )
        candidates.append(CodeSearchResult(
            file_path=path,
            symbol_name=symbol.name,
            symbol_kind=symbol.kind,
            relevance_score=0.25,
            relevance_reasons=["One-hop component dependency of a directly retrieved file"],
            location=CodeLocation(file_path=path, start_line=start, end_line=end),
            snippet=snippet,
        ))
    candidates.sort(key=lambda result: (
        -result.relevance_score, result.file_path, result.location.start_line
    ))
    unique = []
    seen_paths = set()
    for result in candidates:
        if result.file_path in seen_paths:
            continue
        seen_paths.add(result.file_path)
        unique.append(result)
        if len(unique) >= max_results * 2:
            break
    return unique


def analyze_codebase(
    repository_path: Path,
    query: str,
    phase1_relevant_paths: list[str] | None = None,
    max_scan_files: int = 5000,
    max_file_bytes: int = 512_000,
    max_snippet_chars: int = 6000,
    max_results: int = 12,
    embedding_search: EmbeddingSearch | None = None,
) -> RepositoryAnalysis:
    scanned = scan_repository(repository_path, max_scan_files, max_file_bytes)
    parsed_files = []
    limitations = list(scanned.metadata.limitations)
    parse_errors = 0
    parse_error_files = []
    for document in scanned.source_documents:
        try:
            parsed = parse_source(document)
        except (ValueError, TypeError, UnicodeError) as exc:
            logger.warning("Tree-sitter could not parse %s (%s)", document.file_path, type(exc).__name__)
            parse_errors += 1
            parse_error_files.append(document.file_path)
            limitations.append(f"Could not parse {document.file_path}; structural findings may be incomplete.")
            continue
        parsed_files.append(parsed)
        if parsed.parse_error:
            parse_errors += 1
            parse_error_files.append(document.file_path)
            limitations.extend(
                f"{document.file_path}: {message}" for message in parsed.limitations
            )
    metadata = scanned.metadata.model_copy(update={
        "statistics": scanned.metadata.statistics.model_copy(update={
            "parse_errors": parse_errors,
            "files_parsed": sum(not parsed.parse_error for parsed in parsed_files),
        }),
        "limitations": list(dict.fromkeys(limitations)),
        "skipped_files": [
            *scanned.metadata.skipped_files,
            *[
                SkippedFile(
                    file_path=path,
                    reason="Tree-sitter reported syntax errors; partial AST results may be incomplete",
                )
                for path in parse_error_files
            ],
        ],
    })
    symbols = [symbol for parsed in parsed_files for symbol in parsed.symbols]
    dependencies = _component_graph(parsed_files, symbols)
    api_flows = [flow for parsed in parsed_files for flow in parsed.api_flows]
    state_findings = [finding for parsed in parsed_files for finding in parsed.state_findings]
    state_declarations = [item for parsed in parsed_files for item in parsed.state_declarations]
    state_updates = [item for parsed in parsed_files for item in parsed.state_updates]
    hook_dependencies = [item for parsed in parsed_files for item in parsed.hook_dependencies]
    state_uses = [item for parsed in parsed_files for item in parsed.state_uses]
    event_handlers = [item for parsed in parsed_files for item in parsed.event_handlers]
    jsx_prop_bindings = [item for parsed in parsed_files for item in parsed.jsx_prop_bindings]
    input_control_locations = [
        location for parsed in parsed_files for location in parsed.input_control_locations
    ]
    documents = {doc.file_path: doc for doc in scanned.source_documents}
    search_results = _search_results(
        query=query,
        relevant_paths=set(phase1_relevant_paths or []),
        parsed_files=parsed_files,
        documents=documents,
        dependencies=dependencies,
        max_chars=max_snippet_chars,
        max_results=max_results,
        embedding_search=embedding_search,
    )
    unresolved_aliases = any(
        item.module.startswith(("@/", "~/")) for parsed in parsed_files for item in parsed.imports
    )
    if unresolved_aliases:
        metadata.limitations.append(
            "Some project-alias imports (for example @/ or ~/) may not resolve in the component graph."
        )
    return RepositoryAnalysis(
        scan=metadata,
        parsed_files=parsed_files,
        symbols=symbols,
        component_dependencies=dependencies,
        api_flows=api_flows,
        state_findings=state_findings,
        search_results=search_results,
        source_documents=documents,
        state_declarations=state_declarations,
        state_updates=state_updates,
        hook_dependencies=hook_dependencies,
        state_uses=state_uses,
        event_handlers=event_handlers,
        jsx_prop_bindings=jsx_prop_bindings,
        input_control_locations=input_control_locations,
        limitations=metadata.limitations,
    )
