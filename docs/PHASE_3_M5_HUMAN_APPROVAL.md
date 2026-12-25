# Phase 3 — M5 Human Approval

## Purpose
Record auditable human approval decisions at two explicit gates—before code modification (plan approval) and before applying or publishing code (final approval)—bound to immutable artifact hashes. Final approval never merges or publishes code automatically.

## Implementation
- `app/agents/approval_agent.py`: eligibility checks, hash binding, conflict detection and approval history.
- `app/services/phase3_workflow.py` and `app/services/workflow_state_machine.py`: derived workflow status and transition rules.
- `app/api/phase3_routes.py` and `app/api/auth.py`: operator-authenticated approval endpoints.
- `app/schemas/phase3.py`: `ApprovalDecisionRequest`, `ApprovalRecord` and `WorkflowStatusResponse`.

## Approval gates
1. **Plan approval (`stage: "plan"`):** binds to the exact `plan_id`, `plan_version` and `plan_sha256`. Allowed for `approved` only when `status == "awaiting_human_review"`, business rule is verified and root-cause verification is supported with high confidence. Must not reference `diff_sha256` or `code_change_id`.
2. **Final approval (`stage: "final"`):** binds to the exact plan, `code_change_id`, `diff_sha256` and passing `test_run_id`. Blocked unless the latest matching `TestReport` has `overall_status == "passed"` and the current worktree diff matches.

Supported decisions: `approved`, `rejected`, `changes_requested`.

## State and conflict rules
- Approval records are stored atomically under `approvals/<bug_id>/` outside the worktree.
- Duplicate identical decisions and conflicting decisions for the same plan hash and code diff are rejected under the approval artifact lock.
- Changing the plan, diff or test run invalidates prior approval (`valid: false`).
- `test_only` propagates through plan, change, test, approval and workflow artifacts; a successful test-only workflow ends in `test_only_completed`, never `completed`.

## API
- `POST /api/fixes/approvals` — record a `plan` or `final` decision (requires `Authorization: Bearer <WORKFLOW_APPROVAL_TOKEN>` and `reviewer == WORKFLOW_REVIEWER_ID`).
- `GET /api/fixes/{bug_id}/approvals/latest` — read the latest final approval and current validity.
- `GET /api/fixes/approvals/{bug_id}/{plan_id}/history` — read all decisions for a plan.
- `GET /api/fixes/{bug_id}/workflow` — read derived workflow status.

Consult live OpenAPI for exact schemas and required fields.

## Safety requirements
- Fail closed when `WORKFLOW_APPROVAL_TOKEN` or `WORKFLOW_REVIEWER_ID` is unset; reject mismatched reviewer identities.
- Bind decisions to exact hashes so modified artifacts cannot reuse an earlier approval.
- Never infer approval from a successful planning, modification or test response.
- Never commit, push, merge or open a PR from M5 alone.

## Tests
```bash
.venv/bin/python -m pytest -q tests/test_phase3.py
```

Cover missing/invalid operator auth, stale plan versions, diff mismatches, missing/failed tests, duplicate and conflicting decisions, approval invalidation and `test_only_completed` propagation.

## Done when
Both approval gates fail closed without matching hashes and operator authorization, conflicting decisions are rejected, approval history is preserved outside the worktree and `test_only` runs never report production `completed`.
