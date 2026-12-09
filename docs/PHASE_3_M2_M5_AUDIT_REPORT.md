# Phase 3 M2-M5 Technical Audit Report

**Audit date:** 2026-12-09
**Re-audit after remediation:** 2026-12-09

Sections B-H record the initial audit. Section I is the authoritative
post-remediation status and supersedes initial findings that it marks resolved.

## A. Executive Summary

- **Current overall status:** INCOMPLETE (initial audit: FAIL)
- **M2 Fix Planning:** Core implementation verified, but it currently defaults every business-rule ambiguity to `needs_input` and does not persist an explicit production-rule source.
- **M3 Code Modification:** Core approval, worktree isolation, scope, and rollback controls are implemented and verified.
- **M4 Testing:** Test execution now distinguishes `passed`, `failed`, `not_run`, `error`, `timed_out`, and `blocked`; TestReport records the exact diff SHA256. M4 does not independently evaluate free-text acceptance criteria.
- **M5 Human Approval:** Conflicting decisions for the same plan hash/diff are rejected. Test-only mode propagates to downstream artifacts and ends in `test_only_completed`, not production `completed`.
- **Resolved code-level blockers:** Test-only completion mislabeling, conflicting decisions for identical artifacts, missing timeout/error status, false pass with no required test, absent TestReport diff hash, and Pydantic artifact schema errors at API boundaries.
- **Remaining audit limitation:** No versioned RootCauseReport was available for the external managed worktree, so its real end-to-end execution remains NOT VERIFIED. No production premium formula was supplied or inferred.

## B. Implementation Verification

### M2 - Fix Planning Agent

**Verified behavior**

- Accepts `BugAnalysisReport`, `BugAnalysisReportV2`, and `RootCauseReportSnapshot`; snapshot adaptation is implemented in `app/agents/fix_planning_agent.py:299-347`.
- Validates source report citations against exact worktree content and rejects stale or fabricated citations in `app/agents/fix_planning_agent.py:115-213`.
- Rejects dirty worktrees and stale base commits in `app/agents/fix_planning_agent.py:42-62`.
- Records plan ID, version, bug ID, worktree metadata, source commit, report SHA256, evidence, and acceptance criteria in `app/agents/fix_planning_agent.py:140-164` and `app/schemas/fix_plan.py:87-113`.
- Writes plan artifacts atomically and outside the worktree; versioned plan history is preserved in `app/services/fix_artifact_store.py:31-62` and `app/agents/fix_planning_agent.py:261-266`.
- Planning evidence and plan history are covered by `tests/test_fix_planning.py:206-364`.

**Missing or incorrect behavior**

- `RootCauseReportSnapshot` has no report ID field; report traceability is limited to SHA256 and metadata derived from the worktree.
- `_business_rule_from_report()` always produces `needs_input`; it does not validate or distinguish an explicit production rule supplied by a report source. It is implemented at `app/agents/fix_planning_agent.py:299-316`.
- The existing Phase 3 flat artifact `workspace/fix-plans/insurance-premium.json` is a legacy/snapshot-style plan and is not under the versioned `fix-plans/<bug-id>/plan-vNNN.json` layout.

**Relevant tests**

- `tests/test_fix_planning.py`: evidence validation, v1/v2/snapshot support, API validation, version history, and test-only business-rule input.

### M3 - Code Modification Agent

**Verified behavior**

- Backend enforcement loads the exact plan, requires it to be latest, verify worktree metadata/base commit/clean status, and require a verified business rule and plan approval in `app/agents/code_modification_agent.py:64-116`.
- Paths are constrained to POSIX relative paths inside the managed worktree; symlinks and traversal are rejected in `app/agents/code_modification_agent.py:143-194`.
- Changes are constrained to `files_to_modify`; proposed edits must match unique source text in `app/agents/code_modification_agent.py:196-236`.
- Generated content cannot execute arbitrary shell commands; the LLM is converted into structured text replacements.
- The exact diff and SHA256 are captured and the modified-file hashes are recorded in `app/agents/code_modification_agent.py:130-181`.
- Rollback restores original bytes after write or Git failure in `app/agents/code_modification_agent.py:238-271`.
- Main-repository isolation and worktree isolation are covered in `tests/test_phase3.py:294-359`.

**Missing or incorrect behavior**

- M3 only checks `business_rule_validation.status == "verified"` and has no restriction preventing a `test_fixture`/`test_only` rule from production use. This is in `app/agents/code_modification_agent.py:101-104`.
- M3 pre-write checks are strong, but the exception path for unexpected runtime exceptions is not fully exhaustive.

**Relevant tests**

- `tests/test_phase3.py:254-376`: business rule/approval gating, stale patch context, out-of-scope patch, rollback, diff hash, and main-repository isolation.

### M4 - Testing and Regression Agent

**Verified behavior**

- Package managers are detected from `packageManager` or lockfiles in `app/agents/testing_agent.py:247-289`.
- React/Vue/Vite/Next/Node package scripts are detected through package.json, while pytest is detected from pytest/pyproject configuration in `app/agents/testing_agent.py:247-244`.
- Commands execute as argument arrays through `subprocess.Popen` with restricted cwd and environment in `app/agents/testing_agent.py:369-458`.
- Timeout, output truncation, redaction, exit code, duration, command, and timestamp-like generation fields exist.
- Tests are associated with plan ID/version and code-change ID in `app/agents/testing_agent.py:127-164`.
- Worktree diff and changed paths are checked before and after test execution in `app/agents/testing_agent.py:96-112` and `app/agents/testing_agent.py:154-173`.

**Missing or incorrect behavior**

- Public `CheckStatus` is only `passed/failed/not_run/blocked`; `timed_out` and `error` are not representable in `app/schemas/phase3.py:74-105`.
- Timeout is executed as `status="failed"` at `app/agents/testing_agent.py:434-447`, so timeout does not have a distinct status.
- OSError startup is `blocked`, Popen success is passed/failed, and no separate internal execution `error` status exists.
- `TestReport` has no `diff_sha256` field; association relies on code change ID and plan/version, not a direct exact-diff binding.
- Test execution does not preserve stderr separately; it merges stderr into stdout at `app/agents/testing_agent.py:392-399`.

**Relevant tests**

- `tests/test_phase3.py:379-523`: missing integration command, timeout, exact diff binding, missing tests, and code-change requirement.

### M5 - Human Approval Agent

**Verified behavior**

- Plan and final decisions support `approved/rejected/changes_requested` in `app/schemas/phase3.py:112-137`.
- Reviewer, plan SHA256, plan version, comments, and optional diff SHA256 are persisted in `app/agents/approval_agent.py:113-144`.
- Final approval requires completed code change and passed required tests in `app/agents/approval_agent.py:81-106`.
- Approval for changed plans/diffs is invalidated by plan SHA256 or current diff validation in `app/agents/approval_agent.py:147-184`.
- Approval history is versioned and per-plan in `app/agents/approval_agent.py:192-211`.

**Missing or incorrect behavior**

- Initial finding: test-only approvals were not distinguishable downstream. Resolved by persisting `test_only` on change, test, approval, and workflow artifacts; terminal workflow status is `test_only_completed`.
- Initial finding: opposing decisions could be recorded for an identical artifact. Resolved by rejecting a conflicting decision under the approval artifact lock in `app/agents/approval_agent.py:115-120,329-341`.

**Relevant tests**

- `tests/test_phase3.py:450-557`: diff mismatch, missing tests, duplicate decisions, and API workflow.

## C. Test Execution Results

### Collection command

- **Command:** `.venv/bin/python -m pytest --collect-only -q`
- **Actual result:** 89 tests collected successfully.
- **Passed:** 89 collected/0 collected failures.
- **Failed:** 0
- **Skipped:** 0
- **Errors:** 0
- **Note:** Python used project virtualenv Python 3.12.3.

### Phase 3 and worktree command

- **Command:** `.venv/bin/python -m pytest -q tests/test_fix_planning.py tests/test_phase3.py tests/test_worktree_service.py`
- **Actual result:** Exit 0.
- **Passed:** 49
- **Failed:** 0
- **Skipped:** 0
- **Errors:** 0
- **Duration:** 166.68 seconds.

### Full suite command

- **Command:** `.venv/bin/python -m pytest -q`
- **Actual result:** Exit 0.
- **Passed:** 89
- **Failed:** 0
- **Skipped:** 0
- **Errors:** 0
- **Duration:** 198.10 seconds.
- **Warnings:** 3 Pydantic LiteLLM TypedDict warnings from `tests/test_llm.py`; no test failures.

### Static/Git checks

- Inspected `git status`, worktree registration, HEAD commit, branch, and existing artifacts.
- Managed worktree remained clean and at `156c676b1ff5922620e2a84c9728d8f23b76be1b`.
- Main test repository remained on `master` at `156c676b1ff5922620e2a84c9728d8f23b76be1b`.
- No source files were modified during the initial audit. Source and test
  changes made during the later remediation are recorded in Section I.

### Tests only inspected, not executed

No additional test file coverage was listed as inspected-only; the full suite was collected and executed.

## D. Security Findings

| Severity | Description | Evidence | Impact | Recommended remediation |
|---|---|---|---|---|
| Critical | Test-only business rule can be approved and finalized as production rule. | `app/services/fix_plan_workflow.py:72-79`; `app/agents/approval_agent.py:71-79,81-106`; `app/agents/code_modification_agent.py:101-104` | Incorrect production formula could be applied and receive final approval based on a fixture/test-only value. | Permanently block plan approval/final approval/M3 production mode when `test_only=true`; require separate technical-test mode and explicit production reviewer source. |
| High | Approval history permits conflicting decisions and stale terminal state. | `app/agents/approval_agent.py:57-64,147-154,303-318`; `app/services/workflow_state_machine.py:1-24` | A rejected or changes-requested plan/final review may later become approved by a subsequent request. | Update plan/status and approval state atomically; reject conflicting decisions after a terminal rejection or changes-requested state. |
| Medium | Timeout status is semantically lost. | `app/schemas/phase3.py:74-105`; `app/agents/testing_agent.py:434-447` | Auditors cannot distinguish timeout from ordinary test failure. | Add `timed_out` and `error`; map process timeout to `timed_out`, startup/internal failures to `error` or `blocked` consistently. |
| Medium | Test report lacks direct diff SHA256 binding. | `app/schemas/phase3.py:87-105`; `app/agents/testing_agent.py:127-164` | Exact test provenance is indirect through code-change ID rather than explicit diff hash. | Add `diff_sha256` and validate it equals the code-change report and current worktree diff. |
| Medium | Pydantic artifact corruption is not normalized at API boundaries. | `app/api/fix_plan_routes.py:82-96,129-131`; `app/api/phase3_routes.py:97-139,205-207`; Pydantic `model_validate` calls throughout services | Corrupt but valid JSON artifact schemas can cause unhandled internal exceptions or inaccurate 500 responses. | Catch `ValidationError` and map to a safe artifact-integrity error; quarantine invalid artifacts. |
| Low | Test stdout/stderr are merged and no separate stderr field exists. | `app/agents/testing_agent.py:392-399,452-459`; `app/schemas/phase3.py:78-85` | Diagnostic attribution is weaker and logs are more difficult to audit. | Capture separate bounded stdout/stderr summaries with a combined total output limit. |

## E. Workflow Verification

| State transition | Implemented behavior | Audit result |
|---|---|---|
| Plan created | Plan artifact versioned outside worktree. | Verified |
| Business rule unresolved | Plan status becomes `needs_input`/`needs_review` and M3 is blocked. | Verified |
| Human test-only rule supplied | Rule is marked `verified`, `source=test_fixture`, `test_only=true`; downstream artifacts preserve the flag. | Verified after remediation; technical-only |
| Plan approved | Human approval requires exact plan version and approved eligibility. | Verified |
| Rejection | Rejection record created and workflow reports rejected. | Verified; a conflicting decision for the same plan hash is rejected |
| Changes requested | Record created and workflow reports needs review. | Verified; a conflicting decision for the same plan hash is rejected |
| Code modification | Requires latest plan, clean/stale-safe worktree, verified rule, and plan approval. | Verified |
| Tests | Requires approved plan and code-change artifact; executes real commands. | Verified |
| Failed/blocked tests | Final approval is blocked. | Verified |
| Final approval | Requires exact diff, matching TestReport diff hash, and passed required tests. | Verified in automated fixture flow |
| Completed | Production plan can become `completed`; test-only plans become `test_only_completed`. | Verified in automated fixture flow |

## F. insurance-premium Results

- **Missing business rule detected:** Yes. The existing plan at `workspace/fix-plans/insurance-premium.json:1` records that exact premium formula is unspecified.
- **M3 blocked with unverified rule:** Verified. Unit test `test_modification_is_blocked_until_business_rule_and_approval` passes.
- **Test-only rule handling:** Tagged as `test_fixture`/`test_only` across code-change, test, approval, and workflow artifacts. The synthetic API flow ends in `test_only_completed`, not `completed`. This does not validate any production formula.
- **Worktree isolation:** Verified. The managed worktree remained on `fix/insurance-premium` at `156c676b1ff5922620e2a84c9728d8f23b76be1b` and remained clean.
- **Main repository isolation:** Verified by tests and post-audit Git status.
- **Real tests executed:** Yes in temporary integration fixtures and full pytest suite. No real insurance-premium application test command was executed against the external test worktree because no valid Phase 1/2 report or versioned Phase 3 plan exists for that worktree.
- **Real test-only formula:** No formula was invented. The audit did not apply or execute a test-only formula in the existing test worktree.
- **Final approval enforcement:** Passed tests, exact current diff, and TestReport diff hash are required. The test-only outcome is distinct from production completion. The live external worktree flow remains NOT VERIFIED.

## G. Findings and Prioritized Remediation

### P0 - Critical safety or data integrity (initial finding; resolved in Section I)

1. **Test-only rule can become production-approved**
   - **File/line:** `app/services/fix_plan_workflow.py:72-79`; `app/agents/code_modification_agent.py:101-104`; `app/agents/approval_agent.py:71-79,81-106`
   - **Problem:** `test_fixture` rules are promoted to `verified` and accepted by M3/final approval.
   - **Expected behavior:** Test-only mode must remain visibly blocked from production approval and M3 production execution.
   - **Remediation:** Add a persisted `mode=production|test_only` invariant, forbid production plan/final approval and M3 production mode for test-only plans, and require a separate human production business-rule source.
   - **Test needed:** Test-only rule rejects plan approval/final approval by default; technical test mode succeeds only when explicitly requested and never changes plan status to production completed.

### P1 - Core workflow correctness (initial findings; resolved in Section I)

2. **Conflicting approval decisions remain possible**
   - **File/line:** `app/agents/approval_agent.py:57-64,81-106,147-154,303-318`
   - **Problem:** Plan/status artifact is not changed by approval/rejection/changes-requested decisions.
   - **Expected behavior:** Rejection and changes-requested should be terminal or invalidate later approval until a new plan version exists.
   - **Remediation:** Persist workflow state with every decision atomically or derive state and reject conflicting decisions by querying latest decision before recording another one.
   - **Test needed:** Add rejected/changes-requested -> approved conflict tests for plan and final stages.

3. **Timeout status is collapsed into failed**
   - **File/line:** `app/schemas/phase3.py:74-105`; `app/agents/testing_agent.py:434-447`
   - **Problem:** Audit and API cannot distinguish timeout from failure.
   - **Expected behavior:** Return `timed_out`, `error`, `passed`, `failed`, `not_run`, and `blocked` distinctly.
   - **Remediation:** Expand schemas and map process timeout/startup/internal exceptions explicitly.
   - **Test needed:** Timeout asserts `timed_out`; Popen/OSError asserts `error`/`blocked`; missing script asserts `not_run`.

### P2 - Missing functionality or test coverage

4. **Test report lacks direct diff SHA256 (initial finding; resolved in Section I)**
   - **File/line:** `app/schemas/phase3.py:87-105`
   - **Problem:** Test provenance depends on code-change ID but no direct hash exists.
   - **Expected behavior:** Test report records exact diff SHA256.
   - **Remediation:** Add required `diff_sha256` and validate against code-change and current worktree.
   - **Test needed:** Diff mutation after tests invalidates report/final approval.

5. **Corrupt Pydantic artifacts lack normalized API handling (partially resolved in Section I)**
   - **File/line:** `app/api/fix_plan_routes.py:82-96,129-131`; `app/api/phase3_routes.py:97-139,205-207`
   - **Problem:** Schema validation exceptions are not consistently mapped to safe artifact-integrity errors.
   - **Expected behavior:** Corrupt artifacts are reported explicitly without serving partial data.
   - **Remediation:** Catch Pydantic `ValidationError`, return 500/409 with artifact corruption detail, and preserve the invalid file unchanged.
   - **Test needed:** Corrupt plan/change/test JSON is rejected and no state transition occurs.

### P3 - Maintainability or documentation

6. **Existing real artifact format is ambiguous**
   - **File/line:** `workspace/fix-plans/insurance-premium.json`
   - **Problem:** The flat legacy plan can coexist with versioned artifacts and is not discoverable through the current `latest_plan_path()` logic.
   - **Expected behavior:** Artifact format and migration/discovery behavior are explicit.
   - **Remediation:** Document or migrate legacy artifacts and add a compatibility test.
   - **Test needed:** Legacy artifact lookup and migration are deterministic and never selected as a newer plan silently.

## H. Final Verdict

**INCOMPLETE**

## I. Re-audit After Remediation

The initial FAIL was based on workflow gaps, not a failing pytest suite: the
original 89 tests passed but did not cover the unsafe test-only completion
label, conflicting approvals, timeout taxonomy, or the no-required-test case.
The following changes were made:

- Test-only mode now propagates through code-change, test, approval, and
  workflow artifacts. A successful test-only workflow reports
  `test_only_completed`, never production `completed`.
- Conflicting decisions for the same plan hash and code diff are rejected.
- Test checks distinguish `passed`, `failed`, `not_run`, `error`, `timed_out`,
  and `blocked`. A missing required test cannot produce a passed result.
- TestReport stores the exact current diff SHA256; final approval validates it
  against the code-change artifact.
- API routes convert Pydantic artifact schema failures into explicit
  artifact-invalid responses.
- M4 still does not independently evaluate each free-text acceptance
  criterion. A passing configured command establishes only that command
  passed, not production business correctness.

### Post-fix test execution

| Exact command | Result |
|---|---|
| `.venv/bin/python -m pytest -q tests/test_phase3.py::test_modification_rejects_unapproved_plan tests/test_phase3.py::test_required_integration_tests_not_configured_block_final_approval tests/test_phase3.py::test_test_runner_timeout_is_distinct_and_bounded tests/test_phase3.py::test_test_runner_without_required_test_command_is_not_a_pass tests/test_phase3.py::test_tests_and_final_approval_are_bound_to_the_current_diff tests/test_phase3.py::test_conflicting_plan_decision_is_rejected tests/test_phase3.py::test_phase3_api_completes_human_gated_workflow` | 7 passed, 0 failed |
| `.venv/bin/python -m pytest -q tests/test_fix_planning.py tests/test_phase3.py tests/test_worktree_service.py` | 52 passed, 0 failed |
| `.venv/bin/python -m pytest -q tests/test_phase3.py::test_test_runner_captures_nonzero_exit_code tests/test_phase3.py::test_test_runner_start_error_is_distinct tests/test_phase3.py::test_test_runner_limits_output_and_uses_worktree_cwd tests/test_phase3.py::test_test_runner_timeout_is_distinct_and_bounded tests/test_phase3.py::test_test_runner_without_required_test_command_is_not_a_pass` | 5 passed, 0 failed |
| `.venv/bin/python -m pytest -q` | 95 passed, 0 failed, 0 skipped; 3 Pydantic/LiteLLM warnings |
| `.venv/bin/python -m compileall -q app tests && git diff --check` | Passed; no compile or whitespace errors |

Intermediate validation attempts were also recorded: the first targeted run
`.venv/bin/python -m pytest -q tests/test_fix_planning.py tests/test_phase3.py tests/test_worktree_service.py`
after editing failed collection with an `IndentationError` in the newly added
approval helper. After correcting it, that same command ran 49 tests with 2
failures because existing tests expected the old conflict policy and `blocked`
aggregate. Tests and implementation expectations were aligned to the new
explicit policy; the final targeted and full runs above pass.

The initial environment probe `python -m pytest --collect-only -q` also failed
because that `python` resolved to Python 2.7 without pytest. All final test
commands used the project `.venv` Python 3.12.3.

### Outstanding NOT VERIFIED items

- The external `insurance-premium` worktree remained clean at its original
  base commit. No versioned RootCauseReport or versioned plan was available
  to run the real M2-M5 endpoints safely.
- No production premium formula was supplied, and none was inferred.
- M4 has no structured per-acceptance-criterion result; generic test command
  success is not proof that each business acceptance criterion is satisfied.
- The legacy flat `workspace/fix-plans/insurance-premium.json` artifact was
  preserved and not migrated into the versioned artifact directory.
