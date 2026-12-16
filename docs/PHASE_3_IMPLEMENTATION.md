# Phase 3 implementation

Phase 3 extends the existing M1 worktree manager and M2 evidence-based planner
with a human-gated code-change, test and approval workflow. It uses atomic JSON
artifacts under `WORKSPACE_DIR`; no database or background queue is required.

## Responsibilities

- **M1 — Worktree manager:** registers a clean branch/worktree outside the
  source repository and records its bug ID, base commit and ownership.
- **M2 — Fix planning:** validates the Root Cause Report and source evidence,
  saves an immutable `plan-vNNN.json`, and marks unresolved business rules as
  `needs_input`. It does not modify source files.
- **M3 — Code modification:** requires the latest plan, a verified business
  rule and recorded plan approval. The LLM proposes exact before/after text
  edits. Deterministic validation restricts the edit to tracked, non-symlink
  paths in `files_to_modify`. No model-generated command is executed.
- **M4 — Testing:** detects configured Python `pytest` or package scripts, runs
  them only in the managed worktree, applies a timeout and output cap, and
  records each command/result. Required checks that are unavailable are never
  reported as passing.
- **M5 — Human approval:** records plan or final decisions with reviewer,
  timestamp, plan version/hash, and (for final review) diff hash and test-run ID.
  Final approval does not merge or publish code.
- **Approved code application:** applies a patch to the original repository only
  after validating the matching final approval, passing test report, and exact
  approved diff. It verifies the resulting files and rolls back on failure; it
  does not create a commit, push, or pull request.

## Workflow and state transitions

```text
Managed clean worktree
  -> M2 plan
  -> needs_input --human rule clarification--> new plan version
  -> awaiting_human_review --plan approval--> plan_approved
  -> M3 code modification
  -> M4 tests
  -> awaiting_final_approval --final approval--> approved
  -> POST /api/fixes/apply -> applying -> applied
```

`needs_review` plans cannot be executed. Rejected plans stop the workflow.
Missing required test commands, failing required checks, unexpected worktree
changes, stale plans, or changed diffs block final approval. Each endpoint
checks the state required for its action; invalid transitions return HTTP 409.
Test-only workflows that are not applied end with `test_only_completed`.

Business-rule input is recorded as `human_input`. A test fixture can be marked
`test_only`; that flag and a warning are carried into every later artifact.
Test-only rules are for technical workflow verification only and must not be
presented as production requirements. Code-change, test, approval, and workflow
responses preserve the `test_only` marker. A successful test-only workflow ends
with `test_only_completed`, never `completed`.

Test executions distinguish `passed`, `failed`, `not_run`, `error`,
`timed_out`, and `blocked`. A missing required command, or a run with no
required unit/integration/regression check, cannot be reported as passed.

## API

All routes are served by the FastAPI application and appear in `/docs`.
`POST /api/bugs/analyze` runs analysis, creates an M1 worktree and generates an
M2 proposal in one multipart request. Its response includes the report fields
plus `bug_id`, `fix_plan` and `fix_plan_artifact_path`. This is proposal-only:
it does not apply a code patch, and unresolved business rules remain
`needs_input`.

| Method and route | Purpose |
|---|---|
| `POST /api/fixes/plans` | Generate an M2 plan from a complete Root Cause Report |
| `GET /api/fixes/plans/{bug_id}/latest` | Read the latest plan version |
| `GET /api/fixes/plans/{bug_id}/{plan_id}` | Read a particular plan version |
| `POST /api/fixes/plans/{bug_id}/{plan_id}/business-rule` | Record human clarification and create the next plan version |
| `POST /api/fixes/approvals` | Record plan or final `approved`, `rejected`, or `changes_requested` decision |
| `POST /api/fixes/code-modifications` | Generate, validate and apply an approved scoped patch |
| `GET /api/fixes/{bug_id}/code-modifications/latest` | Read changed files and exact diff |
| `POST /api/fixes/tests/run` | Run detected checks in the managed worktree |
| `GET /api/fixes/{bug_id}/tests/latest` | Read the latest TestReport and execution details |
| `GET /api/fixes/{bug_id}/approvals/latest` | Read the latest final approval, including validity |
| `GET /api/fixes/approvals/{bug_id}/{plan_id}/history` | Read all decisions for a plan |
| `POST /api/fixes/apply` | Apply an approved, tested patch to the original repository |
| `GET /api/fixes/{bug_id}/apply/latest` | Read the latest apply result |
| `GET /api/fixes/{bug_id}/workflow` | Read the derived workflow status |

Plan clarification request:

```json
{
  "rule": "The confirmed business requirement goes here.",
  "reviewer": "reviewer-id",
  "test_only": false
}
```

Plan approval request:

```json
{
  "bug_id": "insurance-premium",
  "plan_id": "the-plan-id",
  "plan_version": 2,
  "stage": "plan",
  "decision": "approved",
  "reviewer": "reviewer-id",
  "comments": "Reviewed source evidence and confirmed requirement."
}
```

Final approval includes the exact diff hash returned by the code-change report.
The TestReport stores and validates the same hash:

```json
{
  "bug_id": "insurance-premium",
  "plan_id": "the-plan-id",
  "plan_version": 2,
  "stage": "final",
  "decision": "approved",
  "reviewer": "reviewer-id",
  "diff_sha256": "the-64-character-diff-hash",
  "comments": "Required checks passed and diff reviewed."
}
```

Final approval requires a matching TestReport with `overall_status: "passed"`.
If source changes after approval, the approval endpoint reports it as invalid.
Applying changes requires that valid final approval and the matching approved
patch still exist. The apply request can include `plan_version`,
`code_change_id`, `diff_sha256`, and `target_branch` to bind the request to the
reviewed artifacts and intended branch. A successful apply changes files in the
original repository without creating a commit.

## Configuration and persistence

- `WORKTREE_ROOT` (default `~/.ai-bug-analysis-agent/worktrees`) stores managed
  worktrees and ownership metadata.
- `WORKSPACE_DIR` (default `workspace`) stores Phase 3 artifacts outside the
  target worktree.
- `TEST_TIMEOUT_SECONDS` (default `180`, allowed `1..1800`) bounds each
  configured test/build/lint command.
- `MAX_TEST_OUTPUT_CHARS` (default `12000`, allowed `1024..100000`) caps each
  captured output excerpt.

Plan versions are saved as
`workspace/fix-plans/{bug_id}/plan-vNNN.json`. Patch files and code-change
reports are saved under `code-changes/{bug_id}/`; test logs/reports under
`tests/{bug_id}/`; approval history under `approvals/{bug_id}/`; apply results
under `applies/{bug_id}/`. Each write is atomic, and artifact paths reject
traversal and symlinks.

## Failure recovery

- M3 verifies the source commit, clean starting state, allowed paths and exact
  source text before writing. If an apply or report-persistence step fails, it
  restores the in-memory originals and surfaces the failure.
- The saved unified patch is an additional Git-based recovery record. From the
  managed worktree, review it first; to reverse only that patch, use
  `git apply --reverse -- /path/to/patch.diff`. Do not run this against the main
  repository.
-   A failed, timed-out, unavailable or unconfigured required check is reported
  with its specific status. Resolve the cause and run the test endpoint again;
  do not treat an absent test as a pass.
- If an approval is invalidated by a changed plan, diff or test run, review the
  current artifacts and record a new decision against the exact current hashes.
- Worktree cleanup remains an explicit M1 operation and rejects dirty
  worktrees unless force is deliberately requested. The Phase 3 workflow never
  cleans up user changes automatically.

No phase creates a commit, merges a branch, pushes code, or opens a pull
request.
