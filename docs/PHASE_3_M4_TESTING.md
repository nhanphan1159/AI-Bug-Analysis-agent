# Phase 3 — M4 Testing and Regression

## Purpose
Run configured build, test and lint checks inside the managed Git worktree against the exact M3 code change and report truthful outcomes. Missing, skipped or unavailable required checks must never be reported as passed.

## Implementation
- `app/agents/testing_agent.py`: check discovery, bounded subprocess execution, secret redaction and report persistence.
- `app/api/phase3_routes.py` and `app/schemas/phase3.py`: API and `TestReport` / `TestExecution` schemas.

## Execution behavior
1. Require the approved plan, matching `CodeChangeReport`, unchanged worktree commit and exact `diff_sha256`.
2. Discover only explicitly supported checks without installing dependencies:
   - Python: `pytest.ini` or pytest config in `pyproject.toml` (runs current interpreter's `pytest`).
   - Node: `package.json` scripts (`build`, `test`, `test:unit`, `test:integration`, `test:regression`, optional `lint`) using the package manager declared in `packageManager` or lockfiles.
3. Execute commands as argument arrays via `subprocess.Popen` inside the managed worktree with restricted environment, per-command timeout and bounded/redacted output.
4. Re-verify the worktree diff and changed paths after execution; unexpected mutations block final approval.
5. Persist `TestReport` (including `diff_sha256`, `test_run_id` and `test_only`) and redacted logs outside the worktree.

## Status taxonomy
- `passed`: every required configured check ran and passed (optional checks may be `not_run`).
- `failed`: a required command exited non-zero.
- `timed_out`: a command exceeded `TEST_TIMEOUT_SECONDS`.
- `error`: a command failed to start or encountered an execution error.
- `not_run`: no configured command was found or command was unavailable.
- `blocked`: required checks are missing/unconfigured or the worktree changed during execution.

Passing a configured command proves only that command passed; M4 does not independently evaluate free-text acceptance criteria.

## API
- `POST /api/fixes/tests/run` — run detected checks in the managed worktree.
- `GET /api/fixes/{bug_id}/tests/latest` — read the latest `TestReport` and execution details.

Consult live OpenAPI for exact schemas and required fields.

## Safety requirements
- Never execute LLM-generated commands or install dependencies automatically.
- Run checks only in the managed worktree with timeouts and bounded output.
- Redact sensitive values (keys, tokens, secrets, passwords) from saved logs.
- Bind every `TestReport` directly to `plan_id`, `plan_version`, `code_change_id` and exact `diff_sha256`.

## Tests
```bash
.venv/bin/python -m pytest -q tests/test_phase3.py
```

Cover non-zero exit codes, start errors, timeouts, bounded output/cwd, missing required checks, worktree mutation during tests and exact `diff_sha256` binding.

## Done when
Every check outcome is reported truthfully, missing required checks block final approval, commands stay bounded to the managed worktree, logs are redacted and `TestReport.diff_sha256` matches the current diff.
