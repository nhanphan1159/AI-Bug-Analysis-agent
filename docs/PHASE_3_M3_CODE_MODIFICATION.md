# Phase 3 — M3 Code Modification

## Purpose
Apply minimal, evidence-backed source edits inside a manager-owned Git worktree only after the exact fix plan version and business rules are verified and approved. M3 must never modify the original checkout or execute model-generated shell commands.

## Implementation
- `app/agents/code_modification_agent.py`: patch validation, scoped writes and rollback.
- `app/services/execution_gate.py`: centralized M2-to-M3 authorization gate.
- `app/services/apply_code_service.py`: applies an approved, tested patch to the original repository without committing.
- `app/api/phase3_routes.py` and `app/schemas/phase3.py`: API and request/response models.

## Lifecycle
1. Authorize execution through `authorize_m3_execution`: confirm latest plan, matching bug/worktree metadata, base commit, clean worktree, verified business rule, no blocking questions and valid plan approval.
2. Read only Git-tracked, non-symlink source files listed in `files_to_modify` within configured size limits.
3. Generate structured exact-text replacements (never shell commands).
4. Validate unique matches, non-overlapping edits and patch size bounds.
5. Write changes atomically to the managed worktree, verify written content and confirm changed paths stay inside scope.
6. Persist the unified patch, `diff_sha256`, before/after file hashes and `CodeChangeReport` outside the worktree.

If writing, verification or persistence fails, M3 restores original bytes and reports the failure.

## API
- `POST /api/fixes/code-modifications` — generate, validate and apply a scoped patch in the managed worktree.
- `GET /api/fixes/{bug_id}/code-modifications/latest` — read changed files and exact diff.
- `POST /api/fixes/apply` — apply a final-approved, tested patch to the original repository without committing.
- `GET /api/fixes/{bug_id}/apply/latest` — read the latest apply result.

Consult live OpenAPI for exact schemas and required fields.

## Safety requirements
- Reject stale plans, unapproved plans, missing business rules and blocking questions.
- Reject dirty worktrees, mismatched base commits, untracked files, symlinks and path traversal.
- Restrict edits strictly to `files_to_modify`; reject out-of-scope, duplicate or non-matching replacements.
- Preserve `test_only` propagation on code-change reports when a test-fixture rule is used.
- Leave the original repository untouched until the explicit final-approved apply step.

## Tests
```bash
.venv/bin/python -m pytest -q tests/test_phase3.py tests/test_m2_audit_and_gate.py tests/test_apply_code_workflow.py
```

Cover unapproved plan blocking, missing business rules, stale worktree/commit, symlink/path traversal, out-of-scope edits, rollback on failure, exact `diff_sha256` recording and main-repository isolation.

## Done when
M3 edits only approved files inside a clean managed worktree, rejects unsafe or unapproved requests, rolls back cleanly on error, preserves exact diff/file hashes and never modifies the primary checkout during M3.
