# Phase 3 testing guide

## Run the automated suite

Use the project virtual environment so the repository's declared dependencies
are available:

```sh
.venv/bin/python -m pytest -q
```

Focused Phase 3 tests:

```sh
.venv/bin/python -m pytest -q \
  tests/test_fix_planning.py \
  tests/test_phase3.py
```

The deterministic workflow tests use temporary Git repositories and a stub
LLM. They cover report adaptation, source-evidence checks, plan versioning,
business-rule blocking, plan approval, scoped patch application and rollback,
managed-worktree testing, missing required tests, diff-bound final approval,
duplicate decisions, and API workflow integration. They do not require provider
credentials and do not modify the real insurance-premium repository.

## Test-runner behavior

M4 detects the following configurations without installing packages:

- Python: `pytest.ini` or pytest settings in `pyproject.toml`; executes the
  current Python interpreter's `pytest` module.
- Node/package managers: `package.json` scripts named `build`, `test`,
  `test:unit`, `test:integration`, `test:regression`, and optional `lint`.
  The declared `packageManager` or local lockfile selects `npm`, `pnpm`, `yarn`
  or `bun`.

All commands execute in the registered managed worktree, use argument arrays,
have a per-command timeout, and retain only bounded/redacted output. Commands
are never accepted from the LLM. A configured but unavailable command is
`not_run`; unconfigured required checks are `blocked`; non-zero exits and
timeouts are `failed`. Tests that change the worktree outside the approved diff
block final approval.

The actual insurance-premium demo has a Vite build script but no configured
unit-test script. Therefore, a workflow run against that repository can report
the build result, but required regression coverage remains `not_run` and final
approval must remain blocked until an approved test is configured and run. The
agent does not add a test framework or install packages automatically.

## Manual API workflow

1. Create a managed worktree with `POST /api/fixes/worktrees`.
2. Save the complete Root Cause Report response and send it to
   `POST /api/fixes/plans`.
3. If the returned plan is `needs_input`, submit a human clarification to
   `POST /api/fixes/plans/{bug_id}/{plan_id}/business-rule`. Never supply an
   invented production formula.
4. Review the new plan version and submit a `stage: "plan"` approval.
5. Request M3 with `POST /api/fixes/code-modifications`; review the returned
   exact diff before continuing.
6. Request M4 with `POST /api/fixes/tests/run`. Confirm every required check
   passed and the report refers to the same plan and code-change ID.
7. Submit `stage: "final"` approval with the exact returned `diff_sha256`.
8. Verify `GET /api/fixes/{bug_id}/workflow` and
   `GET /api/fixes/{bug_id}/approvals/latest`.

For technical workflow testing only, the business-rule endpoint accepts
`test_only: true`. Such a rule is labelled in the plan and all later reports;
it must never be treated as an official business requirement.

## End-to-end test data and boundaries

The automated M3-M5 test uses a deterministic React insurance-calculator
fixture based on the reported defect: the submit handler updates amount but
does not update premium. It supplies a clearly labelled test-only rule to
exercise the technical patch/test/approval path. No live LLM call is used and
no official premium formula is asserted.

The production demo repository remains unchanged by the unit/integration suite.
The test fixtures create disposable repositories/worktrees under pytest's
temporary directory. The test runner must not install dependencies, access
provider credentials, or write test artifacts into the target source tree.

## Interpreting status

- `passed`: every required configured check ran and passed; optional checks may
  be `not_run`.
- `failed`: a required command failed or timed out.
- `blocked`: a required test/build was unavailable or not configured, or the
  worktree changed unexpectedly.

Only a `passed` TestReport with a still-current code diff is eligible for final
approval. A clean `pytest` run does not imply that a separate production build,
integration test or manual acceptance scenario passed.
