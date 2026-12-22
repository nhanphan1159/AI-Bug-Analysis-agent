# AI Bug Analysis Agent - Phases 1, 2 and 3

Phase 1/2 provide local, read-only analysis of a bug ticket, an MP4 recording and
a React/Vue source folder. Phase 3 proposes and applies approved changes only
inside a clean, manager-owned Git worktree. M10 can publish the exact final-
approved diff as a feature-branch commit and pull request; it never merges or
pushes directly to the target branch.

## Project roadmap

The complete product roadmap, implementation status, architecture, acceptance criteria, security boundaries, test strategy and prioritized backlog for **all phases (1–4)** are maintained in [`docs/PROJECT_ROADMAP.md`](docs/PROJECT_ROADMAP.md). Use that document as the cross-phase source of truth; this README remains the setup and operational quick-start.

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
can take several minutes. Equivalent multipart request. Unlike the analysis-only CLI, this endpoint
also creates a managed worktree and an M2 fix-plan proposal in the same
request:

```sh
curl --fail-with-body http://127.0.0.1:8000/api/bugs/analyze \
  -F 'title=Checkout total stays stale' \
  -F 'description=Changing quantity does not update the total.' \
  -F 'repo_path=/absolute/path/to/react-or-vue-repo' \
  -F 'video=@/absolute/path/to/recording.mp4;type=video/mp4'
```

The response retains the `BugAnalysisReport` fields at the top level and adds
`bug_id`, `fix_plan` and `fix_plan_artifact_path`. The plan includes proposed
files and changes, evidence, tests, uncertainties and a status. This endpoint
requires a clean Git repository because it creates a managed worktree. It
does not apply a patch without a sufficiently defined business rule. If the
premium formula is
unknown, the plan is returned with `status: "needs_input"` rather than inventing
a formula. Confidence is a model estimate, not a calibrated probability.

Supply an optional `business_rule` multipart field (up to 4000 characters), for
example `-F 'business_rule=premium = Number(amount) * 0.1'`. The exact supplied
rule is retained in the analysis report and passed to fix planning before
questions are generated. Only sufficiently defined requirements are treated as
verified; unrelated, incomplete or conflicting rules leave clarification blocking.
Other unresolved requirements still prevent code modification. A verified rule
and an evidence-supported plan without blocking questions allow this endpoint to
apply changes and run tests in the isolated worktree, pending final human review.

## Phase 2: repository intelligence

Phase 2 also exposes a versioned, analysis-only route. It returns a
`BugAnalysisReport` extended with `repository_intelligence`:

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
frames do not prove an exact click. Reports retain the optional `business_rule`
field alongside the existing Phase 1 fields.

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

## Phase 3: automated bug fixing

### M1: Git Worktree Manager

M1 creates an isolated, manager-owned Git worktree and dedicated fix branch for
each bug. It is the first Phase 3 stage and provides the safe execution
environment used by M2 (fix planning), M3 (code modification), M4 (testing and
regression) and M5 (human approval). The original checkout's working files and
checked-out branch are not used for automated edits.

The manager validates the repository path and Git state, resolves the requested
base ref to an immutable commit SHA, creates the branch/worktree under
`WORKTREE_ROOT`, and records ownership metadata. It rejects dirty source
repositories, invalid refs, branch collisions and worktree path collisions.
Cleanup only accepts a worktree recorded as manager-owned and still registered
with Git; dirty worktrees are rejected unless the caller explicitly requests
force cleanup. The associated fix branch is not deleted.

Implementation: `app/services/worktree_service.py`,
`app/services/git_service.py`, `app/api/fix_routes.py` and
`app/schemas/worktree.py`.

Create a managed worktree:

```sh
curl --fail-with-body http://127.0.0.1:8000/api/fixes/worktrees \\
  -H 'Content-Type: application/json' \\
  -d '{
    "bug_id": "insurance-premium",
    "repo_path": "/path/to/project-test/bug-demo",
    "base_ref": "HEAD"
  }'
```

The response provides the resolved repository root, fix branch, external
worktree path, immutable base commit SHA and creation status. Pass the returned
worktree identity/path to the following Phase 3 stages. The worktree root is
configured by `WORKTREE_ROOT` (default:
`~/.ai-bug-analysis-agent/worktrees`).

Cleanup example:

```sh
curl --fail-with-body -X DELETE http://127.0.0.1:8000/api/fixes/worktrees \\
  -H 'Content-Type: application/json' \\
  -d '{
    "repo_path": "/path/to/project-test/bug-demo",
    "worktree_path": "/path/to/managed-worktrees/bug-demo-<id>/insurance-premium"
  }'
```

Only manager-owned, Git-registered paths can be removed. Review and preserve
local changes before cleanup; normal workflow cleanup must not force-remove a
dirty worktree.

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
  '{bug_id: $bug_id, worktree_path: $worktree_path,
    root_cause_report: ($report[0] | del(.bug_id, .fix_plan, .fix_plan_artifact_path))}' |
curl --fail-with-body http://127.0.0.1:8000/api/fixes/plans \
  -H 'Content-Type: application/json' \
  --data-binary @-
```

Save the JSON response at `$REPORT` before running the standalone M2 command.
The `/api/bugs/analyze` route already runs M1 and M2 in one request; use the
standalone command only when supplying a report from another source. The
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
POST /api/fixes/apply
GET  /api/fixes/{bug_id}/apply/latest
```

Final approval references the exact plan version, code diff hash and test-run
ID. Approval history is preserved as atomic JSON artifacts; a changed plan,
diff or test run makes prior approval invalid. Approval itself never publishes
code; M10 separately verifies the approval before creating a pull request.
The apply endpoint requires a matching final approval and passing tests, then
applies and verifies the approved patch in the original repository without
creating a commit or publishing it.

See [Phase 3 implementation](docs/PHASE_3_IMPLEMENTATION.md) and
[Phase 3 testing](docs/PHASE_3_TESTING.md) for request examples, transitions,
recovery and local verification.

## M6: Backlog integration

Configure the Backlog space URL and API key in the process environment or
`.env`. The API key is sent only in the documented `Backlog-API-Key` header;
do not place it in a query string or commit it.

```sh
export BACKLOG_BASE_URL=https://your-space.backlog.com
export BACKLOG_API_KEY='your-test-key'
```

```text
GET  /api/backlog/issues/{issue_id_or_key}
POST /api/backlog/issues/{issue_id_or_key}/analysis-input
GET  /api/backlog/issues/{issue_id_or_key}/attachments/{attachment_id}
```

The issue response includes its stable numeric ID/key, Backlog URL, project ID
and key/name, selected issue metadata, paginated comments, and attachment
references. The analysis-input request accepts `{"repo_path": "..."}` and
returns the existing Phase 1 `title`, `description`, and `repo_path` input
fields together with the Backlog issue reference and attachment references.
Comments are included in the Phase 1 description; conversion fails rather than
truncating if the 20,000-character limit would be exceeded. Repeating the
request for the same issue and repository returns the stored result with
`processing_status: "already_processed"`; a different repository returns
HTTP 409. This adapter does not invent a video: the existing Phase 1 analysis
endpoint still requires an MP4 upload. Download an authorized issue attachment
through the attachment endpoint if it is the recording to submit.

`BACKLOG_TIMEOUT_SECONDS` sets the HTTP timeout (default 15); `BACKLOG_MAX_RETRIES`
caps retries for safe GETs (default 3); `BACKLOG_MAX_COMMENT_PAGES` bounds
comment pagination (default 50); and `BACKLOG_MAX_ATTACHMENT_BYTES` caps
attachment downloads (default 20 MiB). Retry-After is respected for rate limits.
The optional provider test only runs when all of
`BACKLOG_TEST_BASE_URL`, `BACKLOG_TEST_API_KEY`, and `BACKLOG_TEST_ISSUE_ID`
are explicitly set in the test process.

The client follows the official Backlog API v2 documentation for
[authentication](https://developer.nulab.com/docs/backlog/auth/),
[issue retrieval](https://developer.nulab.com/docs/backlog/api/2/get-issue/),
[comments](https://developer.nulab.com/docs/backlog/api/2/get-comment-list/),
[project metadata](https://developer.nulab.com/docs/backlog/api/2/get-project/),
[attachment lists](https://developer.nulab.com/docs/backlog/api/2/get-list-of-issue-attachments/),
and [attachment downloads](https://developer.nulab.com/docs/backlog/api/2/get-issue-attachment/).

## M7: GitHub integration

The GitHub client uses the official REST API with a fine-grained personal
access token, and rejects every repository not listed in
`GITHUB_ALLOWED_REPOSITORIES`. Use one or more exact `owner/repository` values,
comma-separated:

```sh
export GITHUB_TOKEN='your-fine-grained-token'
export GITHUB_ALLOWED_REPOSITORIES='your-org/your-repository'
```

The read client supports repository metadata, branches, commits, commit
comparisons/diffs, pull requests, check runs and commit statuses. Pull request
creation is idempotent by head/base branch and verifies repository write access;
it never merges. Publication is restricted to the M10 workflow described below,
which binds the GitHub commit to the final M5 approval and exact M4 test/diff
hashes.

For the full M10 publish workflow, configure a fine-grained token restricted to
the allowlisted repository. Required permissions are **Metadata: read**,
**Contents: read and write** (read repository files and create the approved
commit/ref), **Pull requests: write**, and **Actions: read** (CI monitoring).
Do not grant administration or merge permissions. Optional provider tests use
only `GITHUB_TEST_TOKEN` and `GITHUB_TEST_REPOSITORY`, and only make a metadata
read when both are explicitly set.

The client follows GitHub's official documentation for
[repositories](https://docs.github.com/en/rest/repos/repos),
[branches](https://docs.github.com/en/rest/branches/branches),
[commits](https://docs.github.com/en/rest/commits/commits),
[pull requests](https://docs.github.com/en/rest/pulls/pulls),
[check runs](https://docs.github.com/en/rest/checks/runs), and
[commit statuses](https://docs.github.com/en/rest/commits/statuses).

## M8: MCP server

The MCP server uses the official Python SDK (installed and tested as MCP
**2.3.0**) and exposes typed tools that call the existing Phase 1–3 services.
Local development uses stdio. The VS Code workspace configuration is
`.vscode/mcp.json`; it starts the repository's `.venv/bin/python`.
Configure `MCP_ALLOWED_REPO_ROOTS` with only trusted local repository and
evidence directories. Narrow the allowlist for your machine; do not expose a
broad filesystem root.

```sh
export MCP_ALLOWED_REPO_ROOTS=/absolute/path/to/trusted/projects
export MCP_ALLOW_LOCAL_SENSITIVE_TOOLS=true
export MCP_REVIEWER_ID='human-operator'
python -m app.mcp_server
```

The current typed tools are:

- `analyze_bug` and `get_root_cause_report`: Phase 1 analysis and persisted report retrieval.
- `create_worktree` and `cleanup_worktree`: manager-owned worktree lifecycle.
- `create_fix_plan`, `get_fix_plan`, and `provide_business_rule`: Phase 3 planning, retrieval, and human business-rule confirmation.
- `approve_fix_plan` and `approve_final_changes`: persisted human decisions.
- `modify_code`, `get_code_change`, `run_regression_tests`, and `get_test_report`: Phase 3 modification, diff retrieval, and test workflow.
- `apply_approved_changes`: apply the exact final-approved patch to the original repository.
- `get_bug_workflow_status`: retrieve persisted workflow status.
- `create_pull_request`: separate publication operation; invoke only when explicitly requested.

The `analyze_bug` tool requires `bug_id`, `title`, `description`,
`repo_path`, and `video_path`, and accepts an optional `business_rule`. The
current MCP contract accepts a local MP4
path, not a browser URL or uploaded video payload. Both repository and video
paths must be inside `MCP_ALLOWED_REPO_ROOTS`; MP4 files are limited to 100 MiB.

Worktree creation requires a clean allowlisted repository. MCP cleanup is
non-forced and refuses dirty worktrees; review or preserve local changes before
cleanup. Code-modification and test tools require an application-managed
worktree and the existing Phase 3 approvals. The approval tools use the
configured `MCP_REVIEWER_ID`, not a caller-supplied identity. Local sensitive
tools are disabled unless explicitly enabled for a trusted stdio client.

The current MCP M3/M4 path operates in manager-owned Worktrees. Do not treat
the existence of a Direct Branch execution branch or an apply target-branch
field as proof that MCP supports direct in-place branch modification. That
mode requires its own backend implementation and integration tests before
being advertised as supported.

For remote development use Streamable HTTP with a bearer token; never expose
the unauthenticated stdio transport as a network service:

```sh
export MCP_TRANSPORT=streamable-http
export MCP_AUTH_TOKEN='replace-with-a-random-secret'
export MCP_HOST=127.0.0.1
export MCP_PORT=8001
python -m app.mcp_server
```

Connect an MCP client to `http://127.0.0.1:8000/mcp` using
`Authorization: Bearer <MCP_AUTH_TOKEN>`. The server validates every tool
input, returns a typed `{success, data, error}` result, and does not expose
arbitrary shell commands or unrestricted filesystem access. See the [MCP
Python SDK 2.3.0 getting-started](https://py.sdk.modelcontextprotocol.io/get-started/)
and [transport guide](https://py.sdk.modelcontextprotocol.io/run/).

## M10: automated pull requests

Configure `GITHUB_TOKEN` and `GITHUB_ALLOWED_REPOSITORIES` as above, and set
`GITHUB_COMMIT_NAME`/`GITHUB_COMMIT_EMAIL` if the default commit identity is not
suitable. The request names the already-approved plan and managed worktree:

```text
POST /api/fixes/pull-requests
GET  /api/fixes/{bug_id}/pull-requests/latest
GET  /api/fixes/{bug_id}/pull-requests/{plan_id}/ci
```

The publisher requires the latest final M5 approval, an unchanged approved
diff, the exact plan version and a passing M4 report. It also checks that the
managed worktree's `origin` matches the allowlisted GitHub repository and that
the GitHub base branch still points to the plan's source commit. It creates a
deterministic feature commit and branch from the verified changed-file bytes,
compares the remote commit's file paths and blob hashes to the approved report,
and creates or reuses the pull request. The report persists PR ID/number/URL,
commit SHA, plan/diff/test/workflow IDs, and any linked Backlog issue reference.
CI can be refreshed from the status endpoint; failures are reported, never
treated as successful completion. This workflow does not merge or push to the
base branch.

The MCP `create_pull_request` tool uses the same service and requires an
authenticated sensitive-tool context plus the persisted final approval.

The MCP worktree tools complete the local M1 lifecycle: call `create_worktree`
with the bug ID and allowlisted repository path, then pass the returned
`worktree_path` to `create_fix_plan`, `modify_code`, and test tools. Call
`cleanup_worktree` only after preserving any required artifacts; it refuses to
force-remove a dirty worktree.

## M9: resumable workflow orchestration

The LangGraph orchestration reuses the Phase 1–3 services and persists thread
state, human pauses and execution history through a checkpointer. Local
development defaults to a file-backed SQLite checkpointer; production refuses
SQLite and requires PostgreSQL:

```sh
export WORKFLOW_CHECKPOINTER=postgres
export WORKFLOW_DATABASE_URL='postgresql://user:password@localhost:5432/bug_agent'
export WORKFLOW_REVIEWER_ID='human-operator'
export WORKFLOW_APPROVAL_TOKEN='replace-with-a-random-secret'
```

```text
POST /api/workflows
GET  /api/workflows/{workflow_id}
POST /api/workflows/{workflow_id}/resume
```

Resume and PR-create requests require
`Authorization: Bearer <WORKFLOW_APPROVAL_TOKEN>`. Start requests include the
bug/repository/video inputs and allowlisted GitHub
repository/base branch; they may use a Backlog issue instead of a supplied
title/description. A stable `workflow_id` is an idempotency key: replaying the
same start request returns its checkpoint, while different inputs are rejected.
The workflow pauses for a missing business rule, plan approval and final
approval. The reviewer identity comes from `WORKFLOW_REVIEWER_ID`; caller-
supplied identities are not accepted. Rejected plans and failed tests terminate
before code publication. Final approval is validated again against the current
diff and test report before M10 runs.

The workflow history and state are checkpointed outside the worker process and
can be resumed after a restart. SQLite is intended only for local development
and tests; configure a durable PostgreSQL service for production. The graph
does not automatically merge pull requests.

## M11: deployment preparation

The Docker image runs as a non-root user and includes FFmpeg and Git. Compose
starts PostgreSQL, the API, a durable workflow worker and a bearer-protected
Streamable HTTP MCP service. PostgreSQL checkpoints and queue rows use the
`postgres-data` volume; shared workspace artifacts and worktrees use
`workflow-data`. The API `/ready` endpoint checks PostgreSQL-backed workflow
storage; `/health` is a process liveness check.

For local development with Docker Engine and Compose:

```sh
cp .env.example .env
# Edit .env and provide provider credentials only for integrations you use.
docker compose --env-file .env config --quiet
docker compose --env-file .env up --build -d
curl --fail http://127.0.0.1:8000/health
curl --fail http://127.0.0.1:8000/ready
docker compose --env-file .env ps
docker compose --env-file .env logs --tail=100 api worker mcp
```

The sample `.env` values are local placeholders, not production credentials.
Do not expose the bound API or MCP ports publicly without a TLS-terminating
proxy and appropriate access controls. MCP HTTP requests require
`Authorization: Bearer <MCP_AUTH_TOKEN>`. To verify worker/PostgreSQL
connectivity, run
`docker compose --env-file .env exec worker python -m app.worker --check`.
Place trusted local Git checkouts under `./repositories`; containers see them
under `/data/repositories` and use those container paths in API requests.
Restarting the worker is safe: queued jobs are stored in PostgreSQL and
abandoned leases are reclaimed.

For production, set `APP_ENV=production`, use a managed/durable PostgreSQL
service and a secrets manager, and do not use the example passwords or tokens.
Secret files can be mounted read-only and configured with `AI_API_KEY_FILE`,
`BACKLOG_API_KEY_FILE`, `GITHUB_TOKEN_FILE`, `MCP_AUTH_TOKEN_FILE`,
`WORKFLOW_DATABASE_URL_FILE`, `WORKFLOW_APPROVAL_TOKEN_FILE`, or
`SENTRY_DSN_FILE`. In Compose, mount those files below the configured
`SECRETS_DIR` (default `./secrets`) and set the corresponding `*_FILE` path
inside the container (for example `/run/secrets/github_token`). The app validates
that production uses PostgreSQL, a reviewer identity, approval token, GitHub
token and a repository allowlist. Production rollout, ingress/TLS, provider
credentials and database provisioning remain operator-controlled; this project
does not deploy to an account.

Back up PostgreSQL before a rollout:

```sh
docker compose --env-file .env exec -T postgres \
  sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > workflow-db-backup.sql
```

To roll back, stop the services without deleting volumes, redeploy the
previously validated image/revision, then check `/ready` and worker logs.
Preserve `postgres-data` and `workflow-data`; never use `docker compose down -v`
for a rollback. Restore a database backup only as an explicit operator action
after assessing workflow writes since that backup.

## Architecture

| Layer                     | Location                                                                   | Responsibility                                                                          |
| ------------------------- | -------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| API                       | `app/api/bug_routes.py`                                                    | Versioned multipart endpoints, upload limits, cleanup, HTTP errors                      |
| Backlog API               | `app/api/backlog_routes.py`, `app/integrations/backlog.py`                 | Read-only Backlog retrieval, bounded downloads, Phase 1 input mapping and deduplication |
| GitHub integration        | `app/integrations/github.py`, `app/services/pull_request_workflow.py`      | Allowlisted GitHub REST API, approved feature-branch publication, PR and CI             |
| MCP                       | `app/mcp_server.py`, `app/schemas/mcp.py`                                  | Typed MCP tools over stdio or bearer-protected Streamable HTTP                          |
| Fix API                   | `app/api/fix_routes.py`                                                    | Create and safely clean up managed Git worktrees                                        |
| Fix planning API          | `app/api/fix_plan_routes.py`                                               | Generate evidence-validated plans from Root Cause Reports                               |
| Phase 3 API               | `app/api/phase3_routes.py`                                                 | Apply changes, run checks, record approvals and report workflow status                  |
| Orchestration             | `app/workflows/bug_workflow.py`, `app/agents/bug_agent.py`                 | Durable LangGraph workflow plus Phase 1 analysis/enrichment                             |
| Prompts                   | `app/agents/prompts.py`                                                    | Trusted instructions separate from JSON-encoded untrusted data                          |
| LLM                       | `app/services/llm_service.py`                                              | Typed `AnalysisLLM` protocol; LiteLLM adapter for Gemini/OpenAI                         |
| Video                     | `app/services/video_service.py`                                            | FFprobe metadata, FFmpeg JPEG extraction with timestamps                                |
| Repository                | `app/services/repository_service.py`                                       | Read-only Git inventory or bounded source-folder walk and framework detection           |
| Search                    | `app/tools/code_search.py`                                                 | Bounded lexical ranking and match-centered excerpts                                     |
| Schemas                   | `app/schemas/bug_report.py`, `app/schemas/workflow.py`                     | Pydantic inputs to services, workflow state and validated provider outputs              |
| Phase 2 scanner/parser    | `app/services/repository_scanner.py`, `app/services/tree_sitter_parser.py` | Bounded inventory and local structural extraction                                       |
| Phase 2 retrieval/context | `app/services/code_intelligence.py`, `app/services/context_builder.py`     | Relevance ranking and strict character-budgeted LLM context                             |
| Git worktrees             | `app/services/git_service.py`, `app/services/worktree_service.py`          | Validated Git operations, isolated worktrees, ownership and safe cleanup                |
| Fix planning              | `app/agents/fix_planning_agent.py`, `app/schemas/fix_plan.py`              | Read-only source verification, business-rule gates and versioned plans                  |
| Code changes              | `app/agents/code_modification_agent.py`                                    | Apply validated exact-text edits only in approved managed worktrees                     |
| Testing                   | `app/agents/testing_agent.py`                                              | Detect configured checks, run bounded commands and report truthful outcomes             |
| Approval                  | `app/agents/approval_agent.py`                                             | Preserve reviewer decisions tied to plan/diff/test hashes                               |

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

There is no frontend or autonomous tool-calling loop. Phase 3 uses versioned
atomic JSON artifacts under the configured workspace; M9 workflow checkpoints
use SQLite locally or PostgreSQL in production. Blocking media, Git and provider
work runs outside the async API event loop.
Uploads use unique request directories and are deleted on success or failure.

## Limits and errors

| Environment variable              |                                          Default | Meaning                                                                            |
| --------------------------------- | -----------------------------------------------: | ---------------------------------------------------------------------------------- |
| `MAX_VIDEO_FRAMES`                |                                                8 | Uniform samples, 2-24                                                              |
| `MAX_VIDEO_SECONDS`               |                                              600 | Maximum recording duration                                                         |
| `MAX_SOURCE_FILES`                |                                               10 | Maximum excerpts sent to the model                                                 |
| `MAX_FILE_CHARS`                  |                                             6000 | Maximum characters per excerpt                                                     |
| `MAX_SCAN_FILES`                  |                                             5000 | Maximum eligible source files scanned                                              |
| `MAX_FILE_BYTES`                  |                                           512000 | Skip larger local files                                                            |
| `MAX_CONTEXT_CHARS`               |                                            30000 | Maximum serialized v2 context sent to the LLM (5,000-100,000)                      |
| `LLM_TIMEOUT`                     |                                              120 | Timeout per provider call, seconds; retries HTTP 503 up to twice (1s, 2s backoff)  |
| `WORKSPACE_DIR`                   |                                      `workspace` | Temporary-upload parent directory                                                  |
| `WORKTREE_ROOT`                   |             `~/.ai-bug-analysis-agent/worktrees` | External root for managed fix worktrees and ownership records                      |
| `BACKLOG_BASE_URL`                |                                            unset | HTTPS URL of the Backlog space                                                     |
| `BACKLOG_API_KEY`                 |                                            unset | Backlog API key; sent using the `Backlog-API-Key` header                           |
| `BACKLOG_TIMEOUT_SECONDS`         |                                               15 | Timeout for each Backlog API request                                               |
| `BACKLOG_MAX_RETRIES`             |                                                3 | Bounded retries for safe Backlog GET requests                                      |
| `BACKLOG_MAX_COMMENT_PAGES`       |                                               50 | Maximum comment pages fetched for one issue                                        |
| `BACKLOG_MAX_ATTACHMENT_BYTES`    |                                         20971520 | Maximum attachment download size (20 MiB)                                          |
| `GITHUB_API_URL`                  |                         `https://api.github.com` | GitHub REST API root (supports GitHub Enterprise API roots)                        |
| `GITHUB_TOKEN`                    |                                            unset | Fine-grained token sent as a bearer token                                          |
| `GITHUB_ALLOWED_REPOSITORIES`     |                                            unset | Comma-separated `owner/repository` allowlist                                       |
| `GITHUB_TIMEOUT_SECONDS`          |                                               15 | Timeout for each GitHub API request                                                |
| `GITHUB_MAX_RETRIES`              |                                                3 | Bounded retries for safe GitHub GET requests                                       |
| `GITHUB_COMMIT_NAME`              |                          `AI Bug Analysis Agent` | Author and committer identity for approved feature commits                         |
| `GITHUB_COMMIT_EMAIL`             | `ai-bug-analysis-agent@users.noreply.github.com` | Email for approved feature commits                                                 |
| `MCP_TRANSPORT`                   |                                          `stdio` | `stdio` or `streamable-http`                                                       |
| `MCP_HOST`                        |                                      `127.0.0.1` | MCP HTTP bind address                                                              |
| `MCP_PORT`                        |                                             8001 | MCP HTTP bind port                                                                 |
| `MCP_AUTH_TOKEN`                  |                                            unset | Required bearer token for Streamable HTTP and sensitive operations                 |
| `MCP_ALLOW_LOCAL_SENSITIVE_TOOLS` |                                            false | Explicitly enable sensitive tools for trusted stdio clients                        |
| `MCP_REVIEWER_ID`                 |                                            unset | Server-configured identity used by MCP approval tools                              |
| `MCP_ALLOWED_REPO_ROOTS`          |                                            unset | Comma-separated local roots allowed for MCP analysis inputs                        |
| `WORKFLOW_CHECKPOINTER`           |                                         `sqlite` | `sqlite` locally or `postgres` for durable production workflows                    |
| `WORKFLOW_DATABASE_URL`           |                                            unset | PostgreSQL connection URL required for the production checkpointer                 |
| `WORKFLOW_SQLITE_PATH`            |                     `workspace/workflows.sqlite` | Persistent local SQLite checkpoint file                                            |
| `WORKFLOW_REVIEWER_ID`            |                                            unset | Server-configured identity used for workflow human decisions                       |
| `WORKFLOW_APPROVAL_TOKEN`         |                                            unset | Bearer token required for workflow resume and PR publication                       |
| `APP_ENV`                         |                                    `development` | Use `production` to enforce durable PostgreSQL and required production credentials |
| `SENTRY_DSN`                      |                                            unset | Optional privacy-scrubbed error monitoring DSN                                     |
| `*_FILE` secret paths             |                                            unset | Read supported secret values from mounted files instead of environment values      |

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
