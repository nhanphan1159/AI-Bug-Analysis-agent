# Phase 3 — M2 Fix Planning Agent Audit

**Audit date:** 2026-12-09
**Re-audit after remediation:** 2026-12-09
**Status:** Core verified (rule-source gap and legacy flat artifact remain open)

## 1. Summary

M2 creates versioned fix plans outside the managed worktree, validates report
citations against actual source lines, and rejects dirty or stale worktrees.
However, `_business_rule_from_report()` currently defaults every business-rule
ambiguity to `needs_input` and does not persist an explicit production-rule
source.

## 2. Verified Behavior

- Accepts `BugAnalysisReport`, `BugAnalysisReportV2`, and
  `RootCauseReportSnapshot`; snapshot adaptation is implemented in
  `app/agents/fix_planning_agent.py:299-347`.
- Validates source report citations against current worktree content and
  rejects stale or fabricated citations in
  `app/agents/fix_planning_agent.py:115-213`.
- Rejects dirty worktrees and stale base commits in
  `app/agents/fix_planning_agent.py:42-62`.
- Records plan ID, version, bug ID, worktree metadata, source commit, report
  SHA256, evidence, and acceptance criteria in
  `app/agents/fix_planning_agent.py:140-164` and `app/schemas/fix_plan.py:87-113`.
- Writes plan artifacts atomically outside the worktree and preserves versioned
  history in `app/services/fix_artifact_store.py:31-62` and
  `app/agents/fix_planning_agent.py:261-266`.

## 3. Initial Findings & Remediation Status

| Severity / Priority | Finding | Evidence | Status |
|---|---|---|---|
| **Critical / P0** | `test_fixture` rules were promoted to `verified` without clearly distinguishing `test_only` mode from production rules | `app/services/fix_plan_workflow.py:72-79` | **Resolved** (`test_only` now propagates through downstream artifacts and terminates in `test_only_completed`, not `completed`) |
| **Medium / P2** | Corrupt Pydantic artifact schemas were not normalized consistently at API boundaries | `app/api/fix_plan_routes.py:82-96,129-131` | **Partially resolved** (API routes convert schema failures into explicit artifact-invalid responses) |
| **Low / P3** | Legacy flat plan `workspace/fix-plans/insurance-premium.json` is not discoverable via `latest_plan_path()` | `workspace/fix-plans/insurance-premium.json` | **Open** |

## 4. Workflow Transitions

| State transition | Implemented behavior | Audit result |
|---|---|---|
| Plan created | Plan artifact is versioned outside the worktree | Verified |
| Business rule unresolved | Plan status becomes `needs_input`/`needs_review` and M3 is blocked | Verified |
| Human test-only rule supplied | Rule is marked `verified`, `source=test_fixture`, `test_only=true`; downstream artifacts preserve the flag | Verified after remediation (technical-only) |

## 5. Relevant Tests

- `tests/test_fix_planning.py:206-364`: evidence validation, v1/v2/snapshot
  support, API validation, version history, and test-only business-rule input.
- Executed as part of
  `.venv/bin/python -m pytest -q tests/test_fix_planning.py tests/test_phase3.py tests/test_worktree_service.py`:
  **49 passed** (initial) → **52 passed** (post-fix).

## 6. Open Items / Limitations

- `RootCauseReportSnapshot` has no `report_id` field; traceability is limited
  to SHA256 and worktree-derived metadata.
- `_business_rule_from_report()` always returns `needs_input`; it does not
  validate or distinguish an explicit production rule supplied by a report
  source (`app/agents/fix_planning_agent.py:299-316`).
- The legacy flat artifact `workspace/fix-plans/insurance-premium.json` has not
  been migrated to `fix-plans/<bug-id>/plan-vNNN.json`.
- No versioned `RootCauseReport` exists for the external `insurance-premium`
  worktree, so live end-to-end execution remains `NOT VERIFIED`.

## Related Documentation

- [Audit report index](PHASE_3_M2_M5_AUDIT_REPORT.md)
- [M3 Code Modification audit](PHASE_3_M3_CODE_MODIFICATION_AUDIT.md)
- [Phase 3 implementation](PHASE_3_IMPLEMENTATION.md)
