# Phase 3 — M1 Git Worktree Manager

## Purpose
Create an isolated Git worktree and fix branch for each bug so automated changes never run in the developer's primary checkout.

## Implementation
- `app/services/worktree_service.py`: worktree lifecycle and ownership.
- `app/services/git_service.py`: Git operations.
- `app/api/fix_routes.py` and `app/schemas/worktree.py`: API and request/response models.

## Lifecycle
1. Validate repository path, bug identifier and base ref.
2. Resolve the repository root and enforce configured path boundaries.
3. Validate repository state and determine the immutable base commit.
4. Create a dedicated branch and worktree beneath the configured worktree root.
5. Persist ownership metadata: repository, bug ID, branch, path and base SHA.
6. Return the managed worktree identity for downstream M2–M5 operations.

Cleanup must verify manager ownership and Git registration. Dirty worktrees must not be silently discarded. Never force-clean a worktree during normal workflow cleanup.

## API
- `POST /api/fixes/worktrees` — create a worktree.
- `DELETE /api/fixes/worktrees` — clean up a managed worktree.

Use the running API's OpenAPI schema for exact payload fields.

## Safety requirements
- Reject path traversal, symlink escapes and paths outside configured roots.
- Detect branch/path collisions instead of reusing unrelated worktrees.
- Preserve the base commit SHA for audit and stale-source checks.
- Do not modify the original checkout.
- Refuse cleanup when ownership cannot be established or uncommitted changes would be lost.

## Tests
```bash
.venv/bin/python -m pytest -q tests/test_worktree_service.py
```

Include temporary Git repositories, dirty source checkout, invalid refs, collisions, symlink/path traversal, ownership mismatch, dirty cleanup and concurrent creation.

## Done when
Worktree creation/cleanup is deterministic, ownership is verifiable, base SHA is recorded, unsafe paths are rejected and user changes are never force-discarded.
