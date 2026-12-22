# AI Bug Analysis Agent — Copilot instructions

## Source of truth
- The FastAPI/MCP backend is authoritative for bug analysis, fix planning, code modification, testing, approval and apply operations.
- Use the `ai-bug-analysis-agent` MCP server tools. Never silently substitute Copilot-only analysis or edits.
- Before starting, confirm the MCP server is connected and discover its tools. If unavailable, stop and explain how to start/fix it; do not claim the backend was used.
- The backend uses its configured LLM provider. Copilot's selected model is not the backend model.

## Available MCP tools
Use only tools actually exposed by the connected server:
- `analyze_bug`: required `bug_id`, `title`, `description`, `repo_path`, `video_path` (local MP4), and optional `business_rule`.
- `get_root_cause_report`: retrieve the persisted Phase 1 report.
- `create_worktree` / `cleanup_worktree`: manage isolated worktrees.
- `create_fix_plan` / `get_fix_plan`: create and retrieve the evidence-based plan.
- `provide_business_rule`: record the configured reviewer's confirmed business rule for a `needs_input` plan.
- `approve_fix_plan`: record the configured reviewer's plan decision.
- `modify_code` / `get_code_change`: modify code in a manager-owned worktree after plan approval and retrieve the latest code change report/diff SHA256.
- `run_regression_tests` / `get_test_report`: run and retrieve Phase 3 checks.
- `approve_final_changes`: record final approval tied to the exact diff SHA256.
- `apply_approved_changes`: apply the approved worktree patch to its original repository.
- `get_bug_workflow_status`: inspect persisted workflow state.
- `create_pull_request`: separate, explicitly requested operation; never invoke automatically.

There is no separate `analyze_repository` MCP tool in the current server. Repository intelligence is part of the backend bug-analysis/fix-planning services. Do not call nonexistent tool names such as `run_tests`, `request_approval`, or `analyze_repository`.

## Workflow
1. Collect/confirm bug title, observed behavior, expected behavior/business rule, absolute repository path and absolute MP4 path.
2. Generate a unique safe `bug_id`; call `analyze_bug` with all five required arguments.
3. Review the actual Root Cause Report. Use `get_root_cause_report` if needed.
4. Call `create_worktree` using the target repository and bug ID. Preserve the returned `worktree_path`, branch and base commit.
5. Call `create_fix_plan` with the bug ID and returned managed worktree path. Retrieve full details with `get_fix_plan` if needed.
6. If the plan returns `status: "needs_input"` for a missing business rule, collect the confirmed rule from the user and call `provide_business_rule` (producing a new `plan_version`). Present plan, affected files and risks. Wait for explicit user approval before `approve_fix_plan`.
7. After a successful plan approval, call `modify_code`, then `run_regression_tests`.
8. Inspect the actual diff and test report. Report passed, failed and skipped checks accurately. Do not treat skipped checks as passed.
9. Present changed files, diff SHA256, test outcomes and limitations. Wait for explicit final approval.
10. Call `approve_final_changes` with the exact bug ID, plan ID/version and diff SHA256 returned by the backend.
11. Only after successful final approval, call `apply_approved_changes`. Pass the exact IDs/hashes when available and only use fields in the tool schema.
12. Call `get_bug_workflow_status` and report the persisted final state.

## Execution mode and safety
- The current MCP modification/testing flow is manager-owned Worktree mode. Do not claim that MCP supports direct in-place branch modification.
- A target branch can be validated by the apply service, but that does not make M3/M4 direct-branch execution supported.
- Never edit the original repository while preparing or testing a Worktree fix.
- Do not overwrite pre-existing uncommitted changes. Stop if repository/worktree validation fails.
- Never invent IDs, paths, schemas, approvals, hashes, routes or tool outputs. Carry values from real tool responses.
- Never bypass either human approval gate.
- Do not call `cleanup_worktree` before preserving required evidence and confirming it is safe.
- Do not commit, push, open a PR or merge unless the user explicitly requests that separate action.
- If any backend tool returns an error, report it and stop at the failed stage. Do not fake a successful continuation.

## Local setup
The MCP server is configured for stdio in `.vscode/mcp.json`. It uses the repository's `.venv/bin/python`; create/install the project environment before starting it. Configure `MCP_ALLOWED_REPO_ROOTS` to include only trusted local repositories and set `MCP_REVIEWER_ID` to the real local reviewer identity. Sensitive stdio operations are enabled only for a trusted local VS Code client.
