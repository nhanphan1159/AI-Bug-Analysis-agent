# Phase 3 — M2 Evidence-based Fix Planning

## Purpose
Transform the Phase 1 root-cause report and Phase 2 repository evidence into a versioned, reviewable, file-level fix plan. M2 is planning-only and must not edit source files or execute shell commands.

## Implementation
- `app/agents/fix_planning_agent.py`
- `app/services/fix_plan_workflow.py`
- `app/services/fix_artifact_store.py`
- `app/schemas/fix_plan.py`

## Plan contents
A plan should retain bug/worktree identity, source revision, root-cause evidence, target files, proposed changes, expected behavior, test strategy, risks, assumptions, unresolved questions and business-rule requirements.

Plan versions are immutable. A clarification or revision creates a new version; it must not silently mutate an already reviewed plan.

## State and approval
- `needs_input`: evidence or business rules are insufficient; M3 is blocked.
- `awaiting_human_review`: plan is ready for explicit review.
- `plan_approved`: the exact current plan version/hash has been approved.
- Rejected or changes-requested plans cannot proceed to code modification.

Confidence scores are not proof. Never invent a business formula (for example, insurance premium, tax or pricing rules). Record missing rules as unresolved and request clarification. If a test uses an assumption, label it test-only and preserve that label downstream.

## API
- `POST /api/fixes/plans`
- `GET /api/fixes/plans/{bug_id}/latest`
- `GET /api/fixes/plans/{bug_id}/{plan_id}`
- `POST /api/fixes/plans/{bug_id}/{plan_id}/business-rule`
- `POST /api/fixes/approvals` — record the plan review decision.

Consult live OpenAPI for exact schemas and required fields.

## Tests
```bash
.venv/bin/python -m pytest -q tests/test_fix_planning.py tests/test_m2_audit_and_gate.py
```

Cover incomplete reports, unsupported framework metadata, missing evidence, stale source revisions, ambiguous rules, immutable versions, stable hashes, test-only propagation and rejection blocking.

## Done when
Every proposed edit is linked to source evidence and a specific plan version/hash; unresolved requirements block M3; M2 never modifies repository files.
