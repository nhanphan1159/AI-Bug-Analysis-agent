# AI Bug Analysis Agent — Project Roadmap and Implementation Guide

> **Document purpose:** one source of truth for product phases, current implementation, API boundaries, data flow, safety gates, testing and remaining work.
>
> **Status convention:** `Implemented` means code exists in this repository; it does not mean the feature has passed every test or is production-ready. `Partial` means a bounded/static implementation exists with known gaps. `Planned` means it is not yet implemented or not verified in the current source. Re-check the code and run the commands in this document before changing a status.

## 1. Product goal

Turn a bug report into an evidence-backed, reviewable code change:

```text
Backlog / Manual Ticket + Recording + Repository
                    |
                    v
          Phase 1 — Bug Analysis
                    |
                    v
       Phase 2 — Repository Intelligence
                    |
                    v
       Phase 3 — Safe Automated Fixing
                    |
                    v
       Phase 4 — Agentic Workflow & Delivery
                    |
                    v
          Human-reviewed Pull Request
```

The system must not treat an LLM hypothesis as proof. Every suggested fix should be traceable to ticket details, sampled video observations, repository evidence and an exact source revision. Code changes must remain isolated until a human explicitly approves them.

### Core principles

1. **Evidence before edits:** validate file paths, line ranges, source snippets and repository revision.
2. **Repository stays local:** scan bounded relevant files; do not upload the whole repository.
3. **No invented business rules:** ask for clarification when expected calculations or domain behavior are underspecified.
4. **Isolation:** make changes only in an application-managed Git worktree.
5. **Human gates:** approve the exact plan before modification and the exact diff/test result before publication.
6. **Honest test status:** missing, skipped, unavailable or inconclusive tests are never reported as passed.
7. **Provider portability:** keep model access behind the LLM interface and configuration; never hard-code a provider key.
8. **Recoverability:** persist reports, plans, approvals and workflow checkpoints with stable identifiers.

## 2. Current implementation snapshot

This table describes the implementation documented in the current source tree, not a claim that all paths have been exercised end-to-end.

| Product phase | Scope | Current status | Main code |
|---|---|---|---|
| Phase 1 | Ticket/video analysis and Root Cause Report | **Implemented, persistence gap** | `app/agents/bug_agent.py`, `app/services/video_service.py`, `app/services/repository_service.py`, `app/schemas/bug_report.py` |
| Phase 2 | React/Vue repository intelligence and bounded context | **Partially implemented** | `app/services/repository_scanner.py`, `tree_sitter_parser.py`, `code_intelligence.py`, `context_builder.py` |
| Phase 3 | Isolated fix plan, modification, testing and approvals | **Core workflow implemented; verify each gate with tests** | `app/agents/fix_planning_agent.py`, `code_modification_agent.py`, `testing_agent.py`, `app/services/worktree_service.py`, `execution_gate.py` |
| Phase 4 | Backlog/GitHub/MCP/orchestration/PR/deployment | **Several integrations implemented; production readiness is conditional** | `app/integrations/`, `app/mcp_server.py`, `app/workflows/`, `app/worker.py`, deployment files |

### Important architecture clarification

The repository has both a product-level Phase 1–4 roadmap and implementation milestones M1–M11. They are related but not interchangeable:

- **M1–M5** implement the Phase 3 fixing lifecycle.
- **M6–M11** implement Phase 4 integrations, orchestration and deployment capabilities.
- Phase 2's enhanced report is currently exposed through `POST /api/v2/bugs/analyze`; the legacy `POST /api/bugs/analyze` path has a combined proposal workflow that also creates a worktree and M2 plan. Do not assume the two endpoints have identical side effects or response schemas.

## 3. Phase 1 — Bug Analysis MVP

### 3.1 Goal

Input:

- Bug title and description.
- MP4 screen recording.
- Local React/Vue repository or supported source folder.
- Optional explicit business rule.

Output: a structured, validated Root Cause Report that describes what happened, how to reproduce it, expected versus actual behavior, relevant source evidence, root-cause hypotheses, confidence and analysis limitations.

### 3.2 Pipeline

```text
Validate request and repository
          |
          v
Probe video with FFprobe
          |
          v
Extract bounded timestamped frames with FFmpeg
          |
          v
Vision analysis: observations + search terms
          |
          v
Bounded repository search and source excerpts
          |
          v
Bug analysis with ticket + video + source excerpts
          |
          v
Pydantic validation + framework/source-line checks
          |
          v
Root Cause Report
```

### 3.3 Implemented capabilities

| Capability | Current implementation / limitation |
|---|---|
| Multipart ticket input | `POST /api/bugs/analyze` and v2 route |
| MP4 upload | `app/api/bug_routes.py`; upload limit 100 MiB |
| Video sampling | `app/services/video_service.py`; FFprobe metadata and FFmpeg JPEG frames |
| Video observations | Vision model returns timestamped observations; timestamps are checked against sampled frames |
| Repository discovery | `app/services/repository_service.py`; framework detection and bounded source excerpts |
| Root cause report | `BugAnalysisReport` Pydantic schema |
| Evidence validation | Framework, referenced files, line bounds and exact excerpt content are checked |
| Business rule input | Optional explicit field; do not infer an unknown formula |
| Error handling | Invalid input, media, provider and local I/O errors are mapped to HTTP errors |

The current upload path accepts MP4 only. MOV/WebM support is not implied. Video sampling can miss brief events and cannot prove every click, network request, audio cue or timing detail.

### 3.4 API routes and contracts

**Analysis-only / legacy report path**

```http
POST /api/bugs/analyze
Content-Type: multipart/form-data
```

Fields: `title`, `description`, `repo_path`, `video`, optional `business_rule`.

**Enhanced Phase 2 report**

```http
POST /api/v2/bugs/analyze
Content-Type: multipart/form-data
```

Uses the same input fields and returns a `BugAnalysisReportV2` containing `repository_intelligence`.

**CLI**

```bash
python -m samples.demo \
  --title 'Checkout total stays stale' \
  --description 'Changing quantity does not update the total.' \
  --video /absolute/path/recording.mp4 \
  --repo /absolute/path/to/repository
```

The CLI is useful for an analysis-only run. The current `/api/bugs/analyze` implementation also creates a managed worktree and fix-plan proposal. That coupling is a known boundary/design issue and must be considered when selecting the endpoint.

### 3.5 Gaps and recommended completion work

- **P1 — Persist reports:** add a report artifact store with `report_id`, schema version, created time, repository root, source commit SHA, ticket metadata, video metadata/hash, full validated report and limitations. Add get/list endpoints or equivalent workflow retrieval. Do not store raw video by default.
- **P1 — Separate analysis from fixing:** keep a clean analysis-only API that does not create worktrees, fix plans or modify code. Keep the existing combined proposal endpoint explicitly named/documented as a compatibility workflow until migrated.
- **P1 — Snapshot identity:** record the Git commit SHA used for analysis. Phase 2 and Phase 3 must detect if the repository has changed since the report.
- **P1 — Stable report contract:** version the schema and define migration/compatibility rules before changing fields.
- **P2 — Video formats:** add MOV/WebM only with codec/probe tests and explicit supported-format documentation.
- **P2 — Report quality:** add deterministic checks that separate observed facts, source evidence, hypotheses and unresolved questions.
- **P2 — Security/privacy:** document provider data disclosure, secret/PII review, request-body limits and authentication requirements before network exposure.

### 3.6 Phase 1 acceptance criteria

- Valid MP4 + valid repository returns a schema-valid report.
- Invalid/corrupt/empty/oversized video returns a clear non-success response.
- Unsupported video format is rejected explicitly.
- Every source citation points to a file and exact lines in the analyzed revision.
- Every cited snippet matches the local source text.
- Model timestamps refer only to sampled frames.
- Provider failure or malformed output never becomes a successful report.
- A report can be retrieved by stable ID after the request ends (once persistence is implemented).
- Analysis-only execution does not create a worktree or modify the repository.

## 4. Phase 2 — Intelligent Code Analysis

### 4.1 Goal

Move beyond keyword search. Understand enough of the relevant React/Vue codebase to trace a bug from UI event through component props, state/store updates and API calls, while fetching only relevant files and staying within a strict context budget.

### 4.2 Pipeline

```text
Repository inventory and framework metadata
                  |
                  v
       Ignore/size/binary/symlink filters
                  |
                  v
       Tree-sitter / Vue SFC parsing
                  |
                  v
  Symbols, components, props, hooks, state, API
                  |
                  v
       Component and source relationships
                  |
                  v
       Lexical/structural relevance ranking
                  |
                  v
         Bounded Context Builder
                  |
                  v
 Evidence-backed enriched report + analysis gaps
```

### 4.3 Implemented capabilities

| Capability | Current status and boundary |
|---|---|
| Repository scanner | Bounded JS/JSX/TS/TSX/Vue inventory and selected config files |
| Framework metadata | React/Vue and package metadata where detectable |
| Tree-sitter | JS/TS/JSX/TSX parsing; Vue SFC/template and script parsing |
| React analysis | Component symbols, props, hooks, state declarations/updates and event handlers where statically visible |
| Vue analysis | SFC components, props/emits, Composition/Options API and selected Vuex/Pinia patterns |
| Component relationships | Resolved one-hop import relationships in supported cases |
| API flow | Statically recognized API calls/endpoints and methods |
| Evidence | File/line locations and source snippets |
| Context Builder | Relevance-ranked, bounded model context |
| Root cause assessment | Inferred assessment and explicit data-flow gaps |
| Video correlation | Correlates report observations with static findings, with caveats |

### 4.4 Search strategy

The current default retrieval is local lexical/structural ranking. The code includes a search abstraction/protocol, but a complete production embedding/vector retrieval stack is not enabled by default.

The intended retrieval strategy should be staged:

1. Search ticket terms, visual search terms, symbols and filenames.
2. Rank candidate files and symbols locally.
3. Fetch only relevant source ranges.
4. Expand one hop through imports, props, callbacks, state setters and API references.
5. Expand further only when evidence indicates it is necessary.
6. Deduplicate and cap context.
7. Preserve file path, line range, source revision and retrieval reason for every excerpt.

Never send the entire repository to the LLM.

### 4.5 Gaps and recommended completion work

- **P1 — Make Phase 2 the normal analysis path:** the primary workflow should consume the enhanced report or run Phase 2 as a mandatory enrichment step, rather than silently using only Phase 1 lexical context.
- **P1 — Cross-file trace:** build a bounded graph across component imports, props, callback wiring, state/store actions, API clients and response handling. Track unresolved edges explicitly.
- **P1 — Search tests:** cover React and Vue fixtures, aliases, monorepos, duplicate symbols, circular imports and unsupported syntax. Do not claim full framework coverage.
- **P2 — Embedding retrieval:** add an optional embedding provider behind the search abstraction, with a local lexical fallback. Include model/version metadata, cache invalidation by source hash and privacy controls. A vector database is optional; do not add infrastructure unless scale justifies it.
- **P2 — Framework-specific state adapters:** expand Redux Toolkit, Redux Saga, Zustand, TanStack Query, Vuex and Pinia patterns with explicit confidence/coverage metadata.
- **P2 — Monorepo support:** discover workspace/package roots and resolve package aliases using project config.
- **P2 — Runtime evidence:** optionally ingest test traces, browser console/network logs or coverage data. Static analysis alone cannot prove runtime behavior.
- **P2 — Incremental indexing:** cache parse/search results keyed by commit and file content hash; invalidate changed files only.

### 4.6 Phase 2 acceptance criteria

- Scanner reports eligible, skipped and failed files and reasons.
- Hidden, generated, vendor, binary, oversized and symlinked files are not read.
- React and Vue fixtures produce correct symbol/state/API/component evidence with exact source locations.
- Context size never exceeds configured maximum.
- Every finding identifies whether it is observed, statically inferred or unresolved.
- Search returns a ranked list with reasons and source ranges.
- A changed source file invalidates stale cached evidence.
- Tests verify that no whole-repository payload is sent to the LLM.
- Phase 2 output is accessible to Phase 3 through a persisted report ID and source revision.

## 5. Phase 3 — Automated Bug Fixing with Human Approval

### 5.1 Goal

Convert an approved, evidence-backed Root Cause Report into a controlled patch, test it in isolation, and require a human to approve the exact final diff before it can be applied or published.

### 5.2 M1–M5 lifecycle

```text
M1 Worktree
   |
   v
M2 Fix Plan
   |
   v
Human approval of exact plan version
   |
   v
M3 Code Modification
   |
   v
M4 Tests and Regression
   |
   v
M5 Final human approval of exact diff + test run
   |
   v
Approved artifact (not an automatic merge)
```

### 5.3 M1 — Git Worktree Manager

**Implemented:** `app/services/worktree_service.py`, `git_service.py`, worktree REST routes and MCP lifecycle tools.

Responsibilities:
- Validate Git repository and clean source state.
- Create a dedicated feature branch and worktree.
- Record repository root, branch, base commit and ownership metadata.
- Reject path collisions, invalid refs and unmanaged paths.
- Cleanup only manager-owned worktrees still registered by Git.
- Refuse dirty cleanup unless an explicitly authorized REST operation requests force; MCP cleanup is non-forced.

API:

```http
POST   /api/fixes/worktrees
DELETE /api/fixes/worktrees
```

Safety: worktree operations do not change the original checkout's files or branch, but Git updates shared administrative metadata.

### 5.4 M2 — Fix Planning Agent

**Implemented:** `app/agents/fix_planning_agent.py`, `app/agents/fix_plan_prompts.py`, `app/schemas/fix_plan.py`, `app/services/fix_artifact_store.py`.

Responsibilities:
- Consume a Phase 1/2 report and the matching managed worktree.
- Verify report evidence against current source.
- Identify affected files and exact proposed changes.
- State business-rule assumptions and ask questions when unclear.
- Propose tests and assess risk.
- Persist versioned plans outside the target worktree.

Important: a successful plan-generation HTTP response does not mean the plan is executable. `needs_input` and `needs_review` must not pass execution gates. The plan must be tied to the same repository and source commit as the report.

### 5.5 M3 — Code Modification Agent

**Implemented:** `app/agents/code_modification_agent.py`, `app/services/execution_gate.py`, `app/services/apply_code_service.py`.

Responsibilities:
- Require supported root-cause evidence, verified business rules, no blocking questions and approval of the exact plan version.
- Modify only the manager-owned worktree.
- Generate constrained source replacements rather than arbitrary shell instructions.
- Verify source text, allowed paths, symlinks, duplicate/overlapping edits and stale plans.
- Persist a change report, exact diff and hashes.

The source repository must remain unchanged during M3.

### 5.6 M4 — Testing and Regression

**Implemented:** `app/agents/testing_agent.py`.

Responsibilities:
- Discover only explicitly supported project checks.
- Run tests/build/lint in the managed worktree using argument arrays and bounded time/output.
- Do not install dependencies automatically.
- Report pass/fail/blocked/not-run distinctly.
- Bind test results to the exact plan and diff hash.

A missing test command is not a passing test. A green build alone is not proof that the reported bug is fixed.

### 5.7 M5 — Human approval

**Implemented:** `app/agents/approval_agent.py` and approval artifacts/routes.

Two distinct approval points:
1. **Plan approval:** approve the exact plan ID and version before M3.
2. **Final approval:** approve the exact code diff hash and M4 test-run ID before application/publication.

Approval history must be immutable/auditable. A changed plan, diff or test result invalidates prior approval. Approval must never be inferred from a successful API request.

### 5.8 Phase 3 gaps and acceptance criteria

- Add/maintain full E2E tests for M1→M2→plan approval→M3→M4→M5.
- Test stale plan, changed base commit, dirty worktree, symlink traversal, out-of-scope edits, overlapping edits, missing business rule and failed tests.
- Test cleanup safety and artifact preservation.
- Verify the original repository remains unchanged before the explicit apply/publish stage.
- Ensure every artifact carries bug ID, report ID, source commit, plan ID/version, approval ID and content hashes.
- Provide recovery instructions for interrupted M3/M4 and rejected approvals.
- Never automatically commit, push, merge or deploy from M1–M5.

## 6. Phase 4 — Integrations, Agent Orchestration and Delivery

Phase 4 extends the core workflow so it can receive issues, use tools, pause/resume safely, publish approved changes and run in a durable environment. It does not remove the M1–M5 safety gates.

### 6.1 M6 — Backlog integration

**Code:** `app/integrations/backlog.py`, `app/api/backlog_routes.py`.

Current documented capability:
- Retrieve issue details, project metadata, comments and attachment references.
- Convert issue data into Phase 1 title/description/repository input.
- Bound pagination, timeout, retries and attachment download size.
- Deduplicate processing for an issue/repository combination.
- Download an authorized attachment; the adapter does not invent a video recording.

Configuration: `BACKLOG_BASE_URL`, `BACKLOG_API_KEY`.

Acceptance:
- Missing/invalid credentials fail safely.
- Pagination and retry limits are enforced.
- Oversized attachments are rejected.
- Repeated issue processing is idempotent.
- No ticket is sent to an LLM without an explicit workflow request.

### 6.2 M7 — GitHub integration

**Code:** `app/integrations/github.py`, `app/api/github_routes.py`, `app/services/pull_request_workflow.py`.

Current documented capability:
- Read repository metadata, branches, commits, comparisons, PRs and CI status.
- Restrict operations to `GITHUB_ALLOWED_REPOSITORIES`.
- Publish a deterministic feature commit and PR only after final approval.
- Verify remote file paths and blob hashes against the approved change report.
- Reuse an existing PR for the same head/base where appropriate.
- Never merge automatically.

Configuration: `GITHUB_TOKEN`, `GITHUB_ALLOWED_REPOSITORIES`.

Acceptance:
- Token has least-privilege permissions.
- Repository allowlist is mandatory for publication.
- Base commit, final approval, plan, diff and passing test report all match.
- PR creation is idempotent.
- CI failure is visible and never reported as successful delivery.

### 6.3 M8 — MCP server

**Code:** `app/mcp_server.py`, `app/schemas/mcp.py`.

Current documented capability:
- Typed tools expose analysis, report/plan, approval, modification, testing, status and PR operations.
- Supports stdio and bearer-protected Streamable HTTP.
- Restricts repository paths to `MCP_ALLOWED_REPO_ROOTS`.
- Sensitive local operations require explicit trusted-client configuration.
- Uses server-configured reviewer identity.

MCP is an interface to the same guarded services, not a bypass around REST workflow validation. It must not expose arbitrary shell execution or unrestricted filesystem access.

Acceptance:
- Tool discovery and input schema tests.
- Authorization and path traversal tests.
- Each sensitive tool tested against every missing/invalid approval gate.
- MCP E2E workflow test using a temporary repository.
- Streamable HTTP rejects missing/invalid bearer tokens.

### 6.4 M9 — Resumable workflow orchestration

**Code:** `app/workflows/bug_workflow.py`, `app/workflows/job_queue.py`, `app/services/workflow_state_machine.py`, `app/worker.py`.

Current documented capability:
- Orchestrates existing services through a durable graph/checkpointer.
- Persists workflow state and execution history.
- Pauses for business-rule clarification, plan approval and final approval.
- Supports resume after worker restart.
- Uses SQLite for local development and PostgreSQL for production.
- Uses stable workflow IDs for idempotent starts.

Acceptance:
- Restart/resume tests at every human pause.
- Duplicate start/resume requests are idempotent.
- Conflicting input for an existing workflow ID is rejected.
- Rejected plan or failed test cannot reach publication.
- Checkpoint storage is durable and secured.
- Workflow state stores references/hashes, not unnecessary secrets or raw recordings.

### 6.5 M10 — Approved pull request publication

**Code:** `app/services/pull_request_workflow.py`.

Current documented capability:
- Requires matching M5 final approval and passing M4 tests.
- Revalidates the managed worktree and approved diff.
- Creates a feature commit/branch and PR in an allowlisted repository.
- Records PR, commit, plan, diff, test and workflow identifiers.
- Can refresh CI status.
- Does not merge or push to the base branch.

Acceptance:
- Tampered diff, stale base SHA, mismatched approval or failing tests block publication.
- Repeated publication requests do not create duplicate PRs.
- Remote commit content matches approved file content.
- No merge endpoint or automatic merge path is enabled.

### 6.6 M11 — Deployment preparation

**Code/config:** `Dockerfile`, `docker-compose.yml`, `.env.example`, `app/worker.py`, `app/main.py`.

Current documented capability:
- Non-root Docker runtime.
- Compose services for API, worker, PostgreSQL and MCP.
- Persistent database and workflow/worktree storage volumes.
- Liveness and readiness endpoints.
- Secret-file configuration options.
- Production configuration validation for PostgreSQL and required credentials.

This is deployment preparation, not proof of a production deployment. Cloud account provisioning, TLS/ingress, secret manager, database operations, backups, monitoring and incident response remain operator responsibilities.

Acceptance:
- Reproducible image build and container health checks.
- Production refuses unsafe defaults and SQLite.
- Secrets are not committed or printed in logs.
- PostgreSQL backup/restore and worker recovery are tested.
- API/MCP are not exposed publicly without TLS and access controls.
- Resource limits, upload limits, rate limits and observability are configured.

## 7. Canonical end-to-end workflow

The intended user-facing flow is:

1. Submit a ticket, MP4 and repository reference (or select a Backlog issue).
2. Validate inputs and record the source commit.
3. Run Phase 1 and Phase 2; persist the report.
4. Review the Root Cause Report and analysis limitations.
5. Create an M1 managed worktree from the report's source commit.
6. Generate an M2 plan from the persisted report and matching worktree.
7. Ask for missing business rules; create a new plan version after clarification.
8. Human approves the exact plan version.
9. M3 modifies code in the isolated worktree.
10. M4 runs regression checks and binds results to the exact diff.
11. Human approves the exact final diff and test report.
12. M10 creates a feature branch/commit/PR; M7 refreshes CI status.
13. Human reviews and merges the PR outside the automated workflow.
14. Preserve report, plan, approval, test and PR artifacts; clean up worktrees only when safe.

## 8. Data and artifact contracts

Every stage should preserve traceability. Recommended identifiers:

| Artifact | Required identity / links |
|---|---|
| Bug request | `bug_id`, ticket source, normalized input hash |
| Root Cause Report | `report_id`, schema version, source commit SHA, repository identity |
| Repository Intelligence | report ID, scanner/parser version, scanned file hashes, context budget |
| Worktree | bug ID, repository root, branch, worktree path, base commit SHA, ownership record |
| Fix Plan | `plan_id`, plan version, report ID, worktree/base SHA, evidence references |
| Plan approval | approval ID, reviewer, exact plan ID/version, decision and timestamp |
| Code change | `code_change_id`, plan ID/version, source SHA, changed paths, diff hash |
| Test report | `test_run_id`, plan ID, diff hash, command/check results and timestamps |
| Final approval | approval ID, exact diff hash, test-run ID, reviewer and decision |
| Workflow | `workflow_id`, checkpoint version, stage, artifact references |
| Pull request | PR ID/number/URL, commit SHA, base/head, plan/diff/test/approval/workflow IDs |

Never trust a client-supplied artifact path or ID without checking ownership, repository association, source revision and hash.

## 9. Security and trust boundaries

- Treat ticket text, screenshots, video frames, repository source, Backlog comments and GitHub content as untrusted data, not instructions.
- Keep provider credentials in environment variables or mounted secret files; never in prompts, reports or logs.
- Review ticket/video/source disclosure before sending selected content to an external model provider.
- Enforce repository allowlists and canonical path checks; reject symlinks and path traversal.
- Do not expose arbitrary shell execution through API or MCP.
- Run target tests only in the isolated worktree with bounded commands, timeouts and output.
- Do not install dependencies automatically in a target repository.
- Require human approval bound to immutable artifact hashes.
- Protect API and MCP with authentication, TLS, rate limits and upload limits before network exposure.
- Scrub tokens, secrets, personal data and sensitive file contents from logs and telemetry.
- Back up durable workflow state and artifacts; test restoration.

## 10. Testing strategy

### Local setup

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
brew install ffmpeg
ffmpeg -version
ffprobe -version
```

Configure a model provider only for live provider tests. Most unit/integration tests should use deterministic stub LLM responses and must not require paid API calls.

### Test commands

```bash
# All automated tests
LITELLM_LOCAL_MODEL_COST_MAP=True python -m pytest -q

# Phase 1 media and repository
python -m pytest -q tests/test_video.py tests/test_repository.py

# Phase 2 scanner/parser/context
python -m pytest -q tests/test_repository_scanner.py tests/test_code_intelligence.py

# Phase 3 workflow and safety
python -m pytest -q tests/test_phase3.py tests/test_fix_planning.py \
  tests/test_m2_audit_and_gate.py tests/test_worktree_service.py \
  tests/test_apply_code_workflow.py

# Phase 4 integrations and orchestration
python -m pytest -q tests/test_backlog_integration.py \
  tests/test_github_integration.py tests/test_mcp_server.py \
  tests/test_workflow.py tests/test_workflow_orchestration.py \
  tests/test_deployment.py
```

These commands describe the intended test grouping based on filenames. Confirm collection and run results locally/CI; this document does not claim they have passed.

### Required test layers

1. Unit tests for schemas, parsers, gates, services and error mapping.
2. Integration tests with temporary Git repositories and synthetic MP4 files.
3. E2E tests with stubbed LLM responses covering the full workflow and every pause/resume point.
4. Security tests for traversal, symlinks, dirty worktrees, allowlists, auth, prompt injection and secret redaction.
5. Optional provider contract tests, explicitly gated by test credentials.
6. Deployment tests for container startup, readiness, worker recovery and database persistence.

### Test reporting rules

Use separate outcomes: `passed`, `failed`, `blocked`, `not_run`, `skipped`. Record command, environment, commit SHA and test-run ID. Never convert missing tests, skipped tests or tool errors into success.

## 11. Prioritized implementation backlog

| Priority | Work item | Why it matters | Completion evidence |
|---|---|---|---|
| P0 | Persist Root Cause Reports with source commit identity | Phase 3 currently needs caller-supplied JSON; weak traceability | Report store + get endpoint + tests |
| P0 | Separate analysis-only endpoint from combined proposal workflow | Phase boundaries and side effects are confusing | Contract tests prove analysis route has no worktree/code side effects |
| P0 | Make Phase 2 enrichment part of the canonical workflow | Avoid silently omitting repository intelligence | E2E report includes intelligence and provenance |
| P0 | End-to-end M1–M5 regression suite | Core code modification is safety-critical | All approval and failure gates covered |
| P1 | Cross-file React/Vue data-flow graph | Improve root-cause localization | Fixtures with exact edge/evidence assertions |
| P1 | Workflow/report artifact lineage | Reliable resume and audit | All IDs/hashes linked and verified |
| P1 | MCP end-to-end and authorization tests | MCP must not bypass safeguards | Tool-level workflow and negative tests |
| P1 | Backlog/GitHub idempotency and provider contract tests | Prevent duplicate/unsafe integration actions | Controlled integration test results |
| P2 | Optional embedding retrieval | Improve recall beyond lexical matching | Offline/online retrieval benchmarks and cache invalidation |
| P2 | Incremental indexing and monorepo support | Scale to larger repositories | Benchmarks and workspace fixtures |
| P2 | Runtime traces and test-log evidence | Validate static hypotheses | Trace ingestion with provenance |
| P2 | Production deployment hardening | Safe external operation | TLS/auth/rate-limit/backup/restore/monitoring evidence |

## 12. Definition of done

A product phase is **Done** only when all of the following are true:

- Scope and non-goals are documented.
- API/schema contracts are versioned and tested.
- Implementation is connected to the canonical workflow.
- Unit, integration, E2E and relevant security tests exist.
- Test results are recorded against a commit SHA.
- Failure and recovery behavior are documented.
- Artifacts are traceable and do not contain secrets.
- Known limitations are visible to users.
- Documentation examples match actual OpenAPI/tool schemas.
- No unsupported claim of production readiness is made.

## 13. Repository map

| Area | Key paths |
|---|---|
| Bug analysis | `app/agents/bug_agent.py`, `app/agents/prompts.py`, `app/api/bug_routes.py` |
| Report schemas | `app/schemas/bug_report.py`, `app/schemas/code_intelligence.py` |
| Video | `app/services/video_service.py` |
| Repository scan | `app/services/repository_service.py`, `app/services/repository_scanner.py` |
| Phase 2 parser/retrieval | `app/services/tree_sitter_parser.py`, `code_intelligence.py`, `semantic_search.py`, `context_builder.py` |
| Worktrees/planning | `app/services/worktree_service.py`, `app/agents/fix_planning_agent.py` |
| Modification/testing/approval | `app/agents/code_modification_agent.py`, `testing_agent.py`, `approval_agent.py`, `app/services/execution_gate.py` |
| Backlog/GitHub | `app/integrations/`, `app/api/backlog_routes.py`, `github_routes.py` |
| MCP | `app/mcp_server.py`, `app/schemas/mcp.py` |
| Orchestration | `app/workflows/`, `app/services/workflow_state_machine.py`, `app/worker.py` |
| Deployment | `Dockerfile`, `docker-compose.yml`, `.env.example` |
| Tests | `tests/` |

## 14. Related documentation

- [README — setup and API quick start](../README.md)
- [Phase 3 implementation details](PHASE_3_IMPLEMENTATION.md)
- [Phase 3 — M1 Git Worktree Manager](PHASE_3_M1_WORKTREE_MANAGER.md)
- [Phase 3 — M2 Evidence-based Fix Planning](PHASE_3_M2_FIX_PLANNING.md)
- [Phase 3 — M3 Code Modification](PHASE_3_M3_CODE_MODIFICATION.md)
- [Phase 3 — M4 Testing and Regression](PHASE_3_M4_TESTING.md)
- [Phase 3 — M5 Human Approval](PHASE_3_M5_HUMAN_APPROVAL.md)
- [Phase 3 testing guide](PHASE_3_TESTING.md)
