# Implementation Plan: Copilot Multi-Agent Bug Fixing

## Scope
Extend the existing FastAPI/LangGraph application; preserve Phase 1-3 services and existing APIs. Add repository-level GitHub Copilot agent profiles plus a bounded, persistent collaboration log in the existing workflow checkpointer. The orchestrator coordinates subagents; agents do not directly message one another.

## Verified Existing Components
- Bug analysis, code intelligence, fix planning, approvals, worktree isolation, code modification, and test execution exist in `app/agents/`, `app/services/`, and `app/workflows/bug_workflow.py`.
- Workflow checkpoints already persist LangGraph state with SQLite for development or PostgreSQL in production.
- Workflow API exists at `POST/GET /api/workflows` and `POST /api/workflows/{workflow_id}/resume` and has business-rule, plan-approval, and final-approval pauses.
- No `.github/` customization directory exists yet.
- Existing bug workflow is a bounded pipeline, not a multi-agent debate protocol; failures in tests block the workflow rather than triggering a debate/retry loop.

## Architecture Decisions
1. Use supported Copilot custom-agent Markdown profiles (`.github/agents/*.agent.md`); rely on the supported `agent` tool for orchestrator delegation, not unsupported cloud handoff metadata.
2. Make the orchestrator the sole debate coordinator. It runs independent investigations, relays specific objections and evidence between agents, and stops after a bounded number of rounds.
3. Persist collaboration messages in the existing LangGraph workflow checkpoint (no new database). Messages include speaker, type, round, proposal link, evidence, reply link, content, and timestamp.
4. Keep code mutation in the existing managed-worktree path. Human approval remains required at plan and final apply/PR boundaries; do not push/merge automatically.
5. Treat autonomous repair retries as bounded and test-gated; unresolved disputes or exhausted retries pause/escalate rather than asserting success.

## Tasks
1. Add Copilot agents and project instructions with a real relay-based debate protocol.
2. Add typed collaboration messages and bounded-round settings.
3. Add workflow API endpoints to append/read collaboration events through LangGraph checkpoint state.
4. Add backend persistence/API tests and Copilot configuration tests.
5. Document local Copilot + workflow usage and the limits of autonomous retry and human gates.
6. Run focused and full tests, inspect diff, commit one logical change per task. Do not push or create a PR.

## Risks / Limits
- Copilot custom-agent delegation/tool availability depends on the selected Copilot harness and host configuration; only documented aliases will be used, and runtime availability must be tested by the developer's Copilot host.
- The backend has no remote Copilot runtime. Copilot agent messages can be persisted only when the local Copilot agent calls the collaboration API.
- The current backend pipeline does not automatically retry failed test runs; Copilot Orchestrator can coordinate a bounded repair loop only where its selected tools can safely edit and execute in the managed worktree. The loop must stop at max retries and must not publish without explicit authorization.
- A running API process must be restarted after source edits.

## Verification
- Parse custom-agent frontmatter and assert required agent files/tools/instructions.
- Exercise message validation, max-round enforcement, workflow checkpoint persistence, and backward-compatible workflow snapshots.
- Run the complete pytest suite and `git diff --check`.
