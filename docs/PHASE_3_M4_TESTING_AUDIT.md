# Phase 3 — M4 Testing & Regression Agent Audit

**Audit date:** 2026-12-09
**Re-audit after remediation:** 2026-12-09
**Status:** Improved (`timed_out`/`error` and `diff_sha256` resolved; separate `stderr` and acceptance-criteria evaluation remain open)

## 1. Summary

After remediation, M4 distinguishes `passed`, `failed`, `not_run`, `error`,
`timed_out`, and `blocked`, rejects false passes when required tests are
missing, and records the exact `diff_sha256` directly on `TestReport`.

## 2. Verified Behavior

- Detects package managers from `packageManager` or lockfiles in
  `app/agents/testing_agent.py:247-289`.
- Detects React/Vue/Vite/Next/Node scripts from `package.json` and `pytest`
  from pytest/pyproject configuration in `app/agents/testing_agent.py:247-244`.
- Executes commands as argument arrays via `subprocess.Popen` with restricted
  working directory and environment in `app/agents/testing_agent.py:369-458`.
- Captures timeout, output truncation, secret redaction, exit code, duration,
  command, and generation timestamp.
- Associates test runs with plan ID/version and code-change ID in
  `app/agents/testing_agent.py:127-164`.
- Verifies worktree diff and changed paths before and after test execution in
  `app/agents/testing_agent.py:96-112` and `154-173`.

## 3. Initial Findings & Remediation Status

| Severity / Priority | Finding | Evidence | Status |
|---|---|---|---|
| **Medium / P1** | `CheckStatus` lacked `timed_out` and `error`; timeouts were collapsed into `failed` | `app/schemas/phase3.py:74-105`; `app/agents/testing_agent.py:434-447` | **Resolved** (distinct `passed`/`failed`/`not_run`/`error`/`timed_out`/`blocked` statuses now returned) |
| **Medium / P2** | `TestReport` lacked a direct `diff_sha256` binding | `app/schemas/phase3.py:87-105`; `app/agents/testing_agent.py:127-164` | **Resolved** (`diff_sha256` is persisted and validated against the code-change artifact and worktree diff) |
| **Low** | `stderr` is merged into `stdout` with no separate `stderr` field | `app/agents/testing_agent.py:392-399,452-459`; `app/schemas/phase3.py:78-85` | **Open** |

## 4. Workflow Transitions

| State transition | Implemented behavior | Audit result |
|---|---|---|
| Tests | Requires approved plan and code-change artifact; executes real commands | Verified |
| Failed, blocked, or missing required tests | Cannot report `passed`; blocks final approval | Verified |

## 5. Relevant Tests

- `tests/test_phase3.py:379-523`: missing integration command, timeout, exact
  diff binding, missing tests, and code-change requirement.
- Targeted post-fix runs (**5/5 passed**):
  - `test_test_runner_captures_nonzero_exit_code`
  - `test_test_runner_start_error_is_distinct`
  - `test_test_runner_limits_output_and_uses_worktree_cwd`
  - `test_test_runner_timeout_is_distinct_and_bounded`
  - `test_test_runner_without_required_test_command_is_not_a_pass`
- Additional targeted checks passed:
  - `test_required_integration_tests_not_configured_block_final_approval`
  - `test_tests_and_final_approval_are_bound_to_the_current_diff`

## 6. Open Items / Limitations

- M4 does not independently evaluate each free-text acceptance criterion; a
  passing configured command establishes only that the command passed, not
  production business correctness.
- `stdout` and `stderr` remain merged without a separate bounded `stderr`
  field.
- No live application test command was executed against the external
  `insurance-premium` worktree (`NOT VERIFIED`).

## Related Documentation

- [Audit report index](PHASE_3_M2_M5_AUDIT_REPORT.md)
- [M3 Code Modification audit](PHASE_3_M3_CODE_MODIFICATION_AUDIT.md)
- [M5 Human Approval audit](PHASE_3_M5_HUMAN_APPROVAL_AUDIT.md)
- [Phase 3 testing guide](PHASE_3_TESTING.md)
