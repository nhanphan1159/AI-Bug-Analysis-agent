# GitHub Copilot Multi-Agent Bug Fixing

## What is implemented

The repository includes six Copilot profiles under `.github/agents/` and scoped project instructions under `.github/instructions/`. `Bug Orchestrator` is the only coordinator. It can dynamically delegate to the analyzer, architect, fixer, test engineer, and reviewer via Copilot's documented `agent` tool alias. Do not configure `handoffs` frontmatter for GitHub.com cloud agents; it is not supported there. The selected Copilot host must expose the documented `agent` tool and these repository profiles.

The backend reuses LangGraph checkpoints for persistent collaboration history. No new database is introduced. The log endpoint provides an auditable relay trail; it does not itself run a Copilot model or invent agent messages.

## Local setup

1. Open this repository in VS Code with GitHub Copilot Chat using the Copilot harness. All source and agent work is local; the only backend URL is `http://127.0.0.1:8000`.
2. Select **Bug Orchestrator** from the agent picker. Confirm the six `.agent.md` profiles are listed and that the orchestrator has the `agent` tool available.
3. Start the existing FastAPI app and check `/health`. Local SQLite is sufficient for development. Keep the API bound to loopback.
4. Make sure the target checkout is allowlisted. A video is provided as a server-local `video_path` for `/api/workflows`; this endpoint does not upload multipart files. Do not configure workflow inputs for remote GitHub/Backlog publication.

## Protocol

The orchestrator starts or resumes a workflow, then dynamically selects agents based on the defect. Independent first-round findings are relayed as specific objections/questions in later rounds. The coordinator passes the objection text and message ID to the responder; the responder must answer it directly with source evidence. Agents never communicate peer-to-peer. The coordinator records each item before moving on.

```http
POST /api/workflows/{workflow_id}/collaboration/messages
Content-Type: application/json

{
  "agent": "solution-architect",
  "message_type": "objection",
  "round_number": 2,
  "proposal_id": "fix-amount-premium",
  "response_to": "11111111-1111-4111-8111-111111111111",
  "content": "This proposal does not cover repeated submits; the handler uses a state snapshot.",
  "evidence": [
    {
      "file_path": "src/App.jsx",
      "start_line": 8,
      "end_line": 12,
      "excerpt": "const handleSubmit = () => { ... }"
    }
  ]
}
```

Read the persisted debate with:

```sh
curl --fail-with-body -sS \
  http://127.0.0.1:8000/api/workflows/<workflow-id>/collaboration
```

The response includes `messages`, `current_round`, `max_rounds`, `retry_count`, and `max_repair_attempts`. `response_to` must identify an existing message. Rounds beyond `WORKFLOW_MAX_DEBATE_ROUNDS` (default 4, range 1–8) and repair-attempt records beyond `WORKFLOW_MAX_REPAIR_ATTEMPTS` (default 3, range 0–5) are rejected. Set these environment variables before starting the API.

## Bounded fix loop

After an evidence-based decision, the backend uses the existing managed worktree, code-modification and test services. Failed tests trigger bounded local repair/retest cycles with the diagnostics passed to Bug Fixer. Reviewer findings are relayed by the Copilot orchestrator; the backend does not launch a Copilot reviewer itself. Stop and escalate when the limit is reached or evidence is insufficient. Do not enter publication or CI nodes; this local-only task ends after the local diff and test/review report.

No agent may call remote GitHub APIs, modify the user's original branch, push, merge, create a PR, deploy, or apply a change to the original repository. Keep changes on a local branch/worktree. Local commits are optional and must be reported by hash if made. Plan/final workflow approvals remain auditable. Credentials must not be written in agent logs or persisted messages.

## Limits / host verification

Custom-agent file validation and backend persistence are covered by automated tests. This environment cannot launch the user's GitHub Copilot host, so actual agent discovery, model access, and `agent` delegation must still be verified in VS Code by selecting Bug Orchestrator and running a representative task. GitHub's documented frontmatter aliases are used; host policy, account entitlements, and tool availability may still block delegation. A remote cloud agent cannot reach the loopback backend; use a local Copilot workspace and do not deploy the backend to work around this restriction.
