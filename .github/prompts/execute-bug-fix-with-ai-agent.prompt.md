---
name: execute-bug-fix-with-ai-agent
description: Run the full bug analysis and approved fix workflow through the AI Bug Analysis Agent MCP server.
---

# Execute bug fix using the backend agent

Use the `ai-bug-analysis-agent` MCP tools as the execution engine. Do not perform bug analysis or code edits independently with Copilot when the backend tools are available.

First verify MCP connectivity by listing/using the available `ai-bug-analysis-agent` tools. If they are unavailable, stop and explain that MCP must be started; do not fall back silently.

Collect any missing inputs conversationally:
- Bug title and observed behavior
- Expected behavior / business rule
- Absolute path to the target repository
- Absolute path to the MP4 recording (if available)

Then run the actual backend workflow:
1. `analyze_bug`
2. `create_worktree` if needed, then `create_fix_plan`
3. Show the fix plan, affected files, and risks. Wait for explicit approval.
4. `approve_fix_plan`
5. `modify_code`
6. `run_regression_tests`
7. Show the exact diff, SHA256, test outcomes, and skipped tests. Wait for explicit final approval.
8. `approve_final_changes` with the exact diff SHA256 returned by the backend.
9. `apply_approved_changes` only after approval is confirmed.
10. `get_bug_workflow_status` and report the final state.

Never invent IDs or hashes. Preserve Worktree isolation. Never commit, push, create a PR, or merge unless separately requested. Stop on any tool error or failed approval/test gate.