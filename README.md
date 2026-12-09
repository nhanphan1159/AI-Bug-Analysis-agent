# AI Bug Analysis Agent - Phases 1, 2 and 3

Phase 1/2 provide local, read-only analysis of a bug ticket, an MP4 recording and
a React/Vue source folder. Phase 3 can propose and apply approved changes only
inside a clean, manager-owned Git worktree. It never installs target dependencies,
commits, pushes, merges or creates pull requests.

## Setup

Requirements: Python 3.12+, Git, FFmpeg and FFprobe on `PATH`.
Install FFmpeg using your operating system's package manager (macOS:
`brew install ffmpeg`).

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
ffmpeg -version
ffprobe -version
git --version
```

Configure a vision-capable model and a real API key in your shell:

```sh
export AI_MODEL=gemini/gemini-2.5-flash
export GEMINI_API_KEY='your-key'
# Alternatively:
# export AI_MODEL=openai/gpt-4o-mini
# export OPENAI_API_KEY='your-key'
```

`AI_API_KEY` overrides the provider's native key variable. Settings also support a
local `.env` file; never commit credentials. Actual model access depends on your
provider account. Provider calls incur costs.

```sh
# Avoid LiteLLM fetching its optional remote model-cost catalogue:
export LITELLM_LOCAL_MODEL_COST_MAP=True
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Health: <http://127.0.0.1:8000/health>. Interactive API: <http://127.0.0.1:8000/docs>.

## Working local demo

With the server running, supply your own recording and Git repository:

```sh
python -m samples.demo \
  --title 'Checkout total stays stale' \
  --description 'After changing quantity, checkout still displays the old total. Expected: updated total.' \
  --video /absolute/path/to/recording.mp4 \
  --repo /absolute/path/to/react-or-vue-repo
```

The CLI prints the actual validated JSON report; it never substitutes a mock
result. `--repo` accepts either a Git root or a plain source directory. Analysis
can take several minutes. Equivalent multipart request:

```sh
curl --fail-with-body http://127.0.0.1:8000/api/bugs/analyze \
  -F 'title=Checkout total stays stale' \
  -F 'description=Changing quantity does not update the total.' \
  -F 'repo_path=/absolute/path/to/react-or-vue-repo' \
  -F 'video=@/absolute/path/to/recording.mp4;type=video/mp4'
```

The report contains summary, reproduction steps, expected/actual behavior,
framework, relevant files with exact code and line ranges, root-cause hypotheses
with evidence and confidence, suggested solutions, regression tests, unresolved
questions, overall confidence, video observations and analysis limitations.
The authoritative output shape is `BugAnalysisReport` in
[app/schemas/bug_report.py](app/schemas/bug_report.py); it is also exposed in OpenAPI.
Confidence is a model estimate, not a calibrated probability.

## Phase 2: repository intelligence

Phase 2 adds a versioned analysis route; the Phase 1 endpoint and JSON response
remain unchanged:

```sh
curl --fail-with-body http://127.0.0.1:8000/api/v2/bugs/analyze \
  -F 'title=Checkout total stays stale' \
  -F 'description=Changing quantity does not update the total.' \
  -F 'repo_path=/absolute/path/to/react-or-vue-repo' \
  -F 'video=@/absolute/path/to/recording.mp4;type=video/mp4'
```

The v2 response extends `BugAnalysisReport` with `repository_intelligence`:

- Bounded repository inventory, framework/version and language/config metadata.
- Tree-sitter symbols, props/emits, React hooks and Vue composables.
- Resolved one-hop React/Vue component import relationships.
- Statically recognized API calls and state/store patterns.
- Ranked source excerpts with locations and relevance reasons.
- React state declarations/setters, update call sites, hook dependencies, rendered
  state, JSX props/callbacks and event-handler relationships where statically
  visible in the selected components.
- Exact source evidence with line ranges, inferred root-cause assessments,
  video-observation correlations, and explicit data-flow gaps.
- Scan/parser coverage, skipped-file reasons, parse errors and exact bounded
  context-package size.

State-flow and component relationships are static findings, not runtime proof.
Absence findings are scoped to successfully parsed relevant files; sampled video
frames do not prove an exact click. The Phase 1 endpoint and schema are unchanged.

The scanner reads only bounded JS/JSX/TS/TSX/Vue files plus selected config
files; it skips hidden, generated, vendor, binary and oversized inputs. Git
repositories use tracked and non-ignored untracked paths. Plain folders apply
root `.gitignore` rules and exclude common ignored folders; nested ignore files
are not evaluated. Context sent to the model is relevance-ranked and capped by
`MAX_CONTEXT_CHARS`; the inventory and full repository are never uploaded.

React/JS/TS syntax is parsed with Tree-sitter grammars. Vue SFC/template
structure is parsed as HTML, and each Vue script block is parsed with its JS/TS
grammar. Vue Options API, Composition API, Vuex and Pinia patterns are static
signals, not runtime proof. Project-specific aliases and indirect data flow may
not resolve. The default retriever is local lexical/structural ranking; there is
no vector database or embedding API enabled by default.

## Phase 3: isolated and human-gated fixes

The worktree manager prepares a clean, dedicated branch and worktree for the
fix workflow. It accepts a bug ID and repository path independently of the
Phase 1/2 report schema; callers can pass the report's repository path without
coupling Git operations to React, Vue, or analysis details.

```sh
curl --fail-with-body http://127.0.0.1:8000/api/fixes/worktrees \
  -H 'Content-Type: application/json' \
  -d '{
    "bug_id": "insurance-premium",
    "repo_path": "/path/to/project-test/bug-demo",
    "base_ref": "HEAD"
  }'
```

The response includes the resolved repository root, `fix/insurance-premium`
branch, external worktree path, immutable base commit SHA and `created` status.
Creation rejects dirty repositories, invalid refs/branches, existing branches
and path collisions. Cleanup accepts the returned path:

```sh
curl --fail-with-body -X DELETE http://127.0.0.1:8000/api/fixes/worktrees \
  -H 'Content-Type: application/json' \
  -d '{
    "repo_path": "/path/to/project-test/bug-demo",
    "worktree_path": "/path/to/ai-bug-analysis-agent-worktrees/bug-demo-<id>/insurance-premium"
  }'
```

Only paths recorded as manager-owned and still registered by Git can be
removed. Cleanup rejects uncommitted changes unless the request explicitly
sets `"force": true`; the associated branch is never deleted. The manager
serializes create/cleanup operations using a lock under the configured root.
Git necessarily updates its shared administrative metadata (`.git` or the
common Git directory) when registering a worktree and branch; it does not
change the original worktree's checked-out files or branch.

## M2: evidence-based fix plans

Phase 1 returns a `BugAnalysisReport`; Phase 2 returns that report extended with
`repository_intelligence`. Neither analysis endpoint persists its response, so
pass the complete JSON response as `root_cause_report`:

```sh
REPORT=/tmp/insurance-premium-phase1-report.json
jq -n \
  --arg bug_id "insurance-premium" \
  --arg worktree_path "/path/to/managed-worktrees/bug-demo-<id>/insurance-premium" \
  --slurpfile report "$REPORT" \
  '{bug_id: $bug_id, worktree_path: $worktree_path, root_cause_report: $report[0]}' |
curl --fail-with-body http://127.0.0.1:8000/api/fixes/plans \
  -H 'Content-Type: application/json' \
  --data-binary @-
```

Save the unmodified JSON response from `/api/bugs/analyze` or
`/api/v2/bugs/analyze` at `$REPORT` before running the command. No fields are
reconstructed or defaulted. `worktree_path` is the path returned by M1; the
planner resolves the original repository and bug association from M1's manager
record. Missing report fields return FastAPI's structured HTTP 422 validation
details.

The planner verifies that the worktree is application-managed, clean, and still
at its M1 base commit. It scans the worktree read-only, checks report citations
against current code, then validates generated evidence against exact source
lines. It accepts Phase 1/2 reports and an explicit adapter for the supplied
root-cause snapshot format. Missing business rules are marked `needs_input`;
M2 never invents them.

The response contains top-level `bug_id` and `status: "success"`, the structured
`fix_plan`, and its `artifact_path`. Plans are atomically versioned outside the
target worktree at `workspace/fix-plans/<bug_id>/plan-vNNN.json`. The plan
status is separate from generation success. `needs_input` and `needs_review`
are not eligible for execution.

### M3: code modification

Submit an explicit human clarification to create a new plan version, review and
approve that exact version, then request a code modification:

```text
POST /api/fixes/plans/{bug_id}/{plan_id}/business-rule
POST /api/fixes/approvals                 # stage=plan, decision=approved
POST /api/fixes/code-modifications
GET  /api/fixes/{bug_id}/code-modifications/latest
```

The modification agent requires a verified business rule and plan approval. The
LLM proposes exact source-text replacements, not shell commands. Deterministic
checks reject stale plans, non-managed or dirty worktrees, unsafe/symlink paths,
out-of-scope files, duplicate/overlapping edits and non-matching source text.
Patch and change-report artifacts are stored outside the target worktree. The
change report includes the exact diff, hashes, changed files and source commit.

### M4: testing and regression

```text
POST /api/fixes/tests/run
GET  /api/fixes/{bug_id}/tests/latest
```

Tests run only in the managed worktree using configured Python `pytest` or
explicit package scripts (`build`, `test`, `test:integration`,
`test:regression`, and optional `lint`). Commands use argument arrays, a
timeout, bounded output and no automatic dependency installation. Missing or
unavailable required tests are `not_run`/`blocked`, never `passed`. Final
approval is denied unless every required check passed and the worktree diff is
unchanged.

### M5: human approval and workflow status

```text
POST /api/fixes/approvals                 # stage=final
GET  /api/fixes/{bug_id}/approvals/latest
GET  /api/fixes/approvals/{bug_id}/{plan_id}/history
GET  /api/fixes/{bug_id}/workflow
```

Final approval references the exact plan version, code diff hash and test-run
ID. Approval history is preserved as atomic JSON artifacts; a changed plan,
diff or test run makes prior approval invalid. Approval never commits, merges,
pushes or creates a PR.

See [Phase 3 implementation](docs/PHASE_3_IMPLEMENTATION.md) and
[Phase 3 testing](docs/PHASE_3_TESTING.md) for request examples, transitions,
recovery and local verification.

## Architecture

| Layer | Location | Responsibility |
|---|---|---|
| API | `app/api/bug_routes.py` | Versioned multipart endpoints, upload limits, cleanup, HTTP errors |
| Fix API | `app/api/fix_routes.py` | Create and safely clean up managed Git worktrees |
| Fix planning API | `app/api/fix_plan_routes.py` | Generate evidence-validated plans from Root Cause Reports |
| Phase 3 API | `app/api/phase3_routes.py` | Apply changes, run checks, record approvals and report workflow status |
| Orchestration | `app/agents/bug_agent.py` | Video -> targeted search -> report -> optional v2 enrichment and evidence validation |
| Prompts | `app/agents/prompts.py` | Trusted instructions separate from JSON-encoded untrusted data |
| LLM | `app/services/llm_service.py` | Typed `AnalysisLLM` protocol; LiteLLM adapter for Gemini/OpenAI |
| Video | `app/services/video_service.py` | FFprobe metadata, FFmpeg JPEG extraction with timestamps |
| Repository | `app/services/repository_service.py` | Read-only Git inventory or bounded source-folder walk and framework detection |
| Search | `app/tools/code_search.py` | Bounded lexical ranking and match-centered excerpts |
| Schemas | `app/schemas/bug_report.py` | Pydantic inputs to services and validated provider outputs |
| Phase 2 scanner/parser | `app/services/repository_scanner.py`, `app/services/tree_sitter_parser.py` | Bounded inventory and local structural extraction |
| Phase 2 retrieval/context | `app/services/code_intelligence.py`, `app/services/context_builder.py` | Relevance ranking and strict character-budgeted LLM context |
| Git worktrees | `app/services/git_service.py`, `app/services/worktree_service.py` | Validated Git operations, isolated worktrees, ownership and safe cleanup |
| Fix planning | `app/agents/fix_planning_agent.py`, `app/schemas/fix_plan.py` | Read-only source verification, business-rule gates and versioned plans |
| Code changes | `app/agents/code_modification_agent.py` | Apply validated exact-text edits only in approved managed worktrees |
| Testing | `app/agents/testing_agent.py` | Detect configured checks, run bounded commands and report truthful outcomes |
| Approval | `app/agents/approval_agent.py` | Preserve reviewer decisions tied to plan/diff/test hashes |

1. Validate the local source folder before calling the provider.
2. Sample evenly across the recording, including the first and last decodable
   frame. Limit image dimensions to 1024x768. MP4 bytes are never sent to the model.
3. First model call uses ticket + timestamped frames to identify visible states
   and search terms. Reject observations citing unsampled timestamps.
4. Search Git-tracked and non-ignored untracked JS/TS/JSX/TSX/Vue sources.
   For a Git root, use tracked and non-ignored untracked files and disable Git
   filesystem monitor hooks. For a plain folder, walk local source files without
   following symlinks. Reject hidden/generated/vendor paths in both modes. Read
   bounded files locally; send only ranked matching excerpts.
   Match-centered extraction can find relevant code beyond the start of a file.
5. Second model call receives ticket, visual observations and selected code.
   Validate its JSON, framework, unchanged visual observations and exact file/line
   citations before returning the report. Always preserve local search limitations.

There is no database, frontend, autonomous tool-calling loop or background queue;
Phase 3 uses versioned atomic JSON artifacts under the configured workspace.
Blocking media, Git and provider work runs outside the async API event loop.
Uploads use unique request directories and are deleted on success or failure.

## Limits and errors

| Environment variable | Default | Meaning |
|---|---:|---|
| `MAX_VIDEO_FRAMES` | 8 | Uniform samples, 2-24 |
| `MAX_VIDEO_SECONDS` | 600 | Maximum recording duration |
| `MAX_SOURCE_FILES` | 10 | Maximum excerpts sent to the model |
| `MAX_FILE_CHARS` | 6000 | Maximum characters per excerpt |
| `MAX_SCAN_FILES` | 5000 | Maximum eligible source files scanned |
| `MAX_FILE_BYTES` | 512000 | Skip larger local files |
| `MAX_CONTEXT_CHARS` | 30000 | Maximum serialized v2 context sent to the LLM (5,000-100,000) |
| `LLM_TIMEOUT` | 120 | Timeout per provider call, seconds; retries HTTP 503 up to twice (1s, 2s backoff) |
| `WORKSPACE_DIR` | `workspace` | Temporary-upload parent directory |
| `WORKTREE_ROOT` | `~/.ai-bug-analysis-agent/worktrees` | External root for managed fix worktrees and ownership records |

The upload limit is 100 MiB. Title/description limits are 500/20,000 characters.
Git commands time out after 15 seconds; each media command after 30 seconds.
HTTP 400: invalid repository/video; 413: oversized upload; 422: form validation;
502: provider failure, malformed output or unsupported evidence; 503: missing media
tools; 500: local I/O failure. Provider errors do not expose raw responses or keys.
Invalid model output is not silently repaired or replaced with a successful report.

## Tests and offline verification

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True python -m pytest -q
# Full multipart workflow using real local Git and FFmpeg, with a stubbed LLM:
LITELLM_LOCAL_MODEL_COST_MAP=True python -m pytest -q \
  tests/test_workflow.py::test_real_media_git_and_multipart_workflow
```

Worktree integration tests create temporary Git repositories and do not touch
other local repositories.

Tests generate a temporary Git repository and a real synthetic MP4 with FFmpeg.
Provider calls are explicitly stubbed: they validate plumbing and error handling,
not AI reasoning or real provider compatibility. Media tests skip if FFmpeg or
FFprobe is missing; install both for meaningful end-to-end verification.
No live provider result is included or claimed.

## Trust boundaries and limitations

- **Local-only trusted operator tool:** keep bound to loopback. The API has no
  authentication and accepts local repository paths; do not expose it to other
  users or a network. Upload parsing occurs before the application size check;
  a network deployment needs authentication, request-body limits and rate limits.
- **External data disclosure:** real analysis sends the ticket, sampled images,
  and selected source excerpts to the configured provider. Review authorization
  and remove secrets/PII from inputs first. Source extension/ignore filtering is
  not secret detection. No entire repository upload is performed.
- Ticket text, pixels and code can contain prompt injection. They are data, not
  instructions; the model has no execution tools. Prompts cannot guarantee
  immunity to injection or incorrect reasoning.
- Sparse frames can miss brief events and do not establish all clicks, timing,
  audio or network behavior. Reproduction steps can be tentative.
- Phase 1 retrieval is lexical. Phase 2 adds Tree-sitter structure and only a
  one-hop component graph; large/minified files, project aliases, indirect
  dependencies, dynamic API endpoints and monorepo package metadata may be
  missed. Framework detection uses the root package manifest.
- Plain-folder mode applies the root `.gitignore` only; nested ignore files are
  not evaluated. It also excludes hidden and common generated/vendor paths.
  Review the selected source folder before analysis.
- File/line snippets and sampled timestamps are mechanically checked, but
  narrative evidence and causal reasoning still require human review. Confidence
  is not proof. Reports should distinguish observed facts from hypotheses.
- The target repository should remain stable during analysis; this MVP does not
 create an immutable snapshot. Root Cause Reports remain caller-provided, while
 generated Fix Plans are persisted under `workspace/fix-plans/`.
- Worktree operations leave original checked-out files and branch unchanged, but
  Git updates its shared administrative metadata to register the new worktree
  and branch.

Phase 3 changes are human-gated and confined to manager-owned worktrees. Target
tests run only after an explicit API request; no target dependencies are
installed automatically.
