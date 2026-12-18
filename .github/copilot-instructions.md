# AI Bug Analysis Agent — Copilot instructions

## Source of truth
- This repository's FastAPI/MCP backend is the authoritative bug-analysis and fix-execution system.
- For bug analysis, root-cause reports, fix plans, code modifications, and tests, call the `ai-bug-analysis-agent` MCP tools. Do not silently substitute Copilot-only analysis or edits.
- Before a workflow, confirm the MCP server is connected and its tools are available. If not, stop and tell the user how to start/fix MCP; do not claim the backend was used.
- Use the backend's configured LLM provider. Copilot's selected model is not the backend model.

## Workflow
1. Ask for/confirm bug title, description, repository path, and MP4 evidence path.
2. Generate a unique safe bug_id; call `analyze_bug`.
3. Use the report, create or use the backend-managed Worktree, then call `create_fix_plan`.
4. Present the plan and risk assessment. Call `approve_fix_plan` only after explicit user approval.
5. Call `modify_code` and `run_regression_tests`; inspect the returned diff and test report.
6. Present changed files, diff SHA256, test outcomes, skipped checks, and limitations. Do not claim skipped tests passed.
7. Call `approve_final_changes` only after explicit user approval, passing the exact returned diff SHA256.
8. Only after valid final approval, call `apply_approved_changes` to apply the approved patch to the original repository.
9. Report workflow status using `get_bug_workflow_status`.

## Safety
- Prefer Worktree mode. Never edit the original repository directly while preparing or testing a Worktree fix.
- Never invent IDs, paths, schemas, API routes, approvals, test results, or tool outputs. Carry IDs and hashes from actual tool responses.
- Do not bypass either human approval gate.
- Do not call `cleanup_worktree` before preserving required evidence and confirming it is safe.
- Do not create commits, push branches, open PRs, or merge unless the user explicitly requests that separate action.
- Direct Branch mode is a separate execution mode. Do not assume the mere existence of a direct-branch session means M3/M4 are implemented in that mode. Use it only when the backend exposes and documents the complete corresponding workflow.
- If a backend tool returns an error, report it and stop at the failed stage; do not fake a successful continuation.
