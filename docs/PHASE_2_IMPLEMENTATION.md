# Phase 2 implementation — Intelligent Repository Analysis

## Goal

Enrich the Phase 1 Root Cause Report with repository structure and bounded code context. The system should trace likely relationships across relevant React/Vue files without uploading the entire repository to the LLM.

## Current pipeline

1. Inventory eligible repository files and detect framework/configuration metadata.
2. Apply file-count, size, extension, generated/vendor, hidden, binary and symlink filters.
3. Parse supported JavaScript/TypeScript and Vue source structures.
4. Extract symbols, components, props/emits, hooks/composables, state/store patterns and statically visible API calls.
5. Resolve supported component import relationships.
6. Rank relevant symbols and source excerpts.
7. Build a bounded context package under `MAX_CONTEXT_CHARS`.
8. Enrich the Phase 1 report with repository intelligence, evidence, inferred root-cause assessments and explicit data-flow gaps.

## API

```http
POST /api/v2/bugs/analyze
Content-Type: multipart/form-data
```

The response extends `BugAnalysisReport` with `repository_intelligence`. It accepts the same ticket, repository and MP4 inputs as the Phase 1 analysis route.

## Current implementation map

| Responsibility | Source |
|---|---|
| v2 API route | `app/api/bug_routes.py` |
| Phase 2 enrichment | `app/agents/bug_agent.py` |
| Repository inventory | `app/services/repository_scanner.py` |
| Tree-sitter parsing | `app/services/tree_sitter_parser.py` |
| Structural intelligence/retrieval | `app/services/code_intelligence.py` |
| Context budget | `app/services/context_builder.py` |
| Search abstraction | `app/services/semantic_search.py`, `app/tools/code_search.py` |
| Report schemas | `app/schemas/code_intelligence.py`, `app/schemas/bug_report.py` |

## Current coverage and limitations

- Scanner covers bounded JS/JSX/TS/TSX/Vue files and selected configuration files.
- React/JS/TS syntax uses Tree-sitter grammars.
- Vue SFC/template structure is parsed as HTML; Vue script blocks use JS/TS parsing.
- React hooks/state and selected Vue Composition/Options API, Vuex and Pinia patterns are static signals.
- Component relationships are currently limited to supported, resolved one-hop imports.
- API calls and state/store patterns are statically recognized; runtime behavior is not proven.
- The default retriever is local lexical/structural ranking. A complete vector database/embedding API is not enabled by default.
- Project aliases, indirect flows, dynamic endpoints, monorepo package relationships and unsupported syntax may not resolve.
- Plain-folder scanning applies the root `.gitignore`; nested ignore files are not evaluated.

## Context and privacy

The scanner reads files locally and sends only ranked, bounded excerpts to the model. The complete repository inventory and full repository are not uploaded. The configured `MAX_CONTEXT_CHARS` caps serialized Phase 2 context. Source filtering is not secret detection; inspect repositories for secrets and sensitive data before analysis.

## Priority improvements

1. Make Phase 2 enrichment part of the canonical persisted report/workflow.
2. Add bounded multi-hop tracing across imports, props, callbacks, state/store actions, API clients and response handling.
3. Add monorepo/workspace and project alias resolution.
4. Add framework-specific adapters for Redux Toolkit, Redux Saga, Zustand, TanStack Query, Vuex and Pinia with explicit coverage metadata.
5. Add optional embedding retrieval behind the existing abstraction, preserving lexical fallback and local-first behavior.
6. Add content-hash/commit-keyed incremental indexing and cache invalidation.
7. Optionally ingest runtime browser/network/test traces as separately labelled evidence.

## Acceptance criteria

- Every finding includes source path, line range and evidence type.
- Scanner reports scanned/skipped/failed files and reasons.
- Context never exceeds the configured budget.
- Tests prove hidden/generated/vendor/binary/oversized/symlink inputs are excluded.
- React and Vue fixtures cover symbols, component edges, state, events and API patterns.
- Findings distinguish static inference from runtime facts.
- Stale cached findings are invalidated when source content changes.
- The LLM receives only selected excerpts, never the entire repository.
