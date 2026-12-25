# Phase 3 — M5 Human Approval Agent Audit

**Audit date:** 2026-12-09
**Re-audit after remediation:** 2026-12-09
**Status:** Verified (conflict rejection and `test_only_completed` resolved)

## 1. Summary

M5 binds reviewer decisions to exact plan SHA256, `diff_sha256`, and
`test_run_id` values. After remediation, conflicting decisions for the same
artifact are rejected and `test_only` workflows terminate in
`test_only_completed` rather than production `completed`.

## 2. Verified Behavior

- Plan and final decisions support `approved`, `rejected`, and
  `changes_requested` in `app/schemas/phase3.py:112-137`.
- Reviewer, plan SHA256, plan version, comments, and optional `diff_sha256`
  are persisted in `app/agents/approval_agent.py:113-144`.
- Final approval requires a completed code change, passing required tests, and
  a matching `TestReport.diff_sha256` in
  `app/agents/approval_agent.py:81-106`.
- Changed plans or diffs invalidate prior approvals in
  `app/agents/approval_agent.py:147-184`.
- Approval history is versioned and stored per plan in
  `app/agents/approval_agent.py:192-211`.

## 3. Initial Findings & Remediation Status

| Severity / Priority | Finding | Evidence | Status |
|---|---|---|---|
| **Critical / P0** | Approvals for `test_only` rules were not distinguishable from production approvals downstream | `app/agents/approval_agent.py:71-79,81-106` | **Resolved** (`test_only` is persisted on downstream artifacts and ends in `test_only_completed`) |
| **High / P1** | Conflicting decisions (for example, `rejected` → `approved`) could be recorded for an identical artifact | `app/agents/approval_agent.py:57-64,147-154,303-318`; `app/services/workflow_state_machine.py:1-24` | **Resolved** (conflicting decisions are rejected under the approval artifact lock at `app/agents/approval_agent.py:115-120,329-341`) |
| **Medium / P2** | Corrupt Pydantic artifact schemas were not normalized consistently at API boundaries | `app/api/phase3_routes.py:97-139,205-207` | **Partially resolved** (API routes convert schema failures into explicit artifact-invalid responses) |

## 4. Workflow Transitions

| State transition | Implemented behavior | Audit result |
|---|---|---|
| Plan approved | Requires exact plan version and approval eligibility | Verified |
| Rejection | Records rejection and reports rejected workflow state | Verified; conflicting decision for same plan hash is rejected |
| Changes requested | Records decision and reports needs-review workflow state | Verified; conflicting decision for same plan hash is rejected |
| Final approval | Requires exact diff, matching `TestReport.diff_sha256`, and passing required tests | Verified in automated fixture flow |
| Completed | Production plans end in `completed`; `test_only` plans end in `test_only_completed` | Verified in automated fixture flow |

## 5. Relevant Tests

- `tests/test_phase3.py:450-557`: diff mismatch, missing tests, duplicate
  decisions, and API workflow integration.
- Targeted post-fix tests passed:
  - `test_conflicting_plan_decision_is_rejected`
  - `test_tests_and_final_approval_are_bound_to_the_current_diff`
  - `test_phase3_api_completes_human_gated_workflow`
- Executed as part of
  `.venv/bin/python -m pytest -q tests/test_fix_planning.py tests/test_phase3.py tests/test_worktree_service.py`:
  **49 passed** (initial) → **52 passed** (post-fix).

## 6. Open Items / Limitations

- Live external `insurance-premium` execution remains `NOT VERIFIED` because no
  versioned report or plan is available for that worktree.
- No production premium formula was supplied or inferred to confirm real
  business behavior.

## Related Documentation

- [Audit report index](PHASE_3_M2_M5_AUDIT_REPORT.md)
- [M4 Testing audit](PHASE_3_M4_TESTING_AUDIT.md)
- [Phase 3 implementation](PHASE_3_IMPLEMENTATION.md)
