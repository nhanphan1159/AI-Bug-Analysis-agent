---
name: execute-bug-fix-with-ai-agent
description: Run the backend bug analysis and human-approved fix workflow through the AI Bug Analysis Agent MCP server.
---

# Execute bug fix using AI Bug Analysis Agent

Use the connected `ai-bug-analysis-agent` MCP server as the execution engine. Do not perform independent Copilot-only bug analysis or code edits when the backend tools are available.

## Preflight
1. Confirm the MCP server is connected.
2. Discover the actual tools and schemas. If the server or required tools are unavailable, stop and explain the connection issue. Do not claim MCP was used.
3. Collect any missing inputs conversationally:
   - Bug title and observed behavior
   - Expected behavior and business rule
   - Absolute path to the target local repository
   - Absolute path to an MP4 recording
4. Confirm the repository and video paths are inside the configured `MCP_ALLOWED_REPO_ROOTS`.

## Backend workflow
1. Generate a unique safe `bug_id`.
2. Call `analyze_bug(bug_id, title, description, repo_path, video_path, business_rule=...)`. The current MCP contract requires a local MP4 path; do not omit it or pass a browser URL. Pass `business_rule` when the user has already provided a clear rule.
3. Inspect the returned Root Cause Report. Call `get_root_cause_report` to retrieve the persisted report if needed.
4. Call `create_worktree` and retain the exact returned `worktree_path`, branch name and base commit.
5. Call `create_fix_plan` with `bug_id` and the returned `worktree_path`. Use `get_fix_plan` to retrieve the plan if needed.
6. If the plan is `needs_input` awaiting a business rule, obtain the confirmed rule from the user and call `provide_business_rule`. Present the plan, evidence, affected files and risk assessment. Wait for explicit user approval.
7. Call `approve_fix_plan` with the exact plan ID/version and the user's decision.
8. Only after the backend confirms plan approval, call `modify_code`.
9. Call `run_regression_tests`, then inspect `get_test_report`. Report every failed, skipped or not-run check accurately.
10. Present the actual diff, changed files, SHA256 and test results. Wait for explicit final approval.
11. Call `approve_final_changes` with the exact bug ID, plan ID/version, decision and diff SHA256.
12. Only after successful final approval, call `apply_approved_changes` using fields supported by its discovered schema and the exact IDs/hashes returned by the backend.
13. Call `get_bug_workflow_status` and report the persisted final state.

## Current capability boundaries
- Current server tool names include `analyze_bug`, `get_root_cause_report`, `create_worktree`, `cleanup_worktree`, `create_fix_plan`, `get_fix_plan`, `provide_business_rule`, `approve_fix_plan`, `modify_code`, `get_code_change`, `run_regression_tests`, `get_test_report`, `approve_final_changes`, `apply_approved_changes`, `create_pull_request` and `get_bug_workflow_status`.
- There is no separate `analyze_repository`, `run_tests` or `request_approval` tool in the current server. Use only discovered names.
- Current M3/M4 MCP execution is through a manager-owned Worktree. Do not claim direct in-place branch modification is supported until the backend implements and tests that execution mode.
- Creating a PR is a separate action and requires an explicit user request.

## Safety
- Never invent tool results, IDs, file paths, approvals, test outcomes or hashes.
- Never bypass plan approval or final approval.
- Never apply code after rejected, missing, stale or mismatched approval.
- Stop on tool errors, failed tests, invalid paths or repository conflicts.
- Do not commit, push, create a PR or merge unless explicitly requested.
- Preserve worktree artifacts and evidence; do not clean up a dirty worktree.
