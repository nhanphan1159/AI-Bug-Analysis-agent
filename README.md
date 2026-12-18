## M8: MCP server

The MCP server uses the official Python SDK (installed and tested as MCP
**2.3.0**) and exposes typed tools that call the existing Phase 1–3 services.
Local development uses stdio. The VS Code workspace configuration is
` .vscode/mcp.json `; it starts the repository's `.venv/bin/python` and
allows trusted repositories under the configured parent workspace directory.
Review and narrow `MCP_ALLOWED_REPO_ROOTS` for your machine rather than
allowing an unnecessarily broad filesystem root.

```sh
export MCP_ALLOWED_REPO_ROOTS=/absolute/path/to/trusted/projects
export MCP_ALLOW_LOCAL_SENSITIVE_TOOLS=true
export MCP_REVIEWER_ID='human-operator'
python -m app.mcp_server
```

The current typed tools are:

- `analyze_bug` and `get_root_cause_report`: Phase 1 analysis and persisted report retrieval.
- `create_worktree` and `cleanup_worktree`: manager-owned worktree lifecycle.
- `create_fix_plan` and `get_fix_plan`: Phase 3 planning and retrieval.
- `approve_fix_plan` and `approve_final_changes`: persisted human decisions.
- `modify_code`, `run_regression_tests`, and `get_test_report`: Phase 3 modification and test workflow.
- `apply_approved_changes`: apply the exact final-approved patch to the original repository.
- `get_bug_workflow_status`: retrieve persisted workflow status.
- `create_pull_request`: separate publication operation; invoke only when explicitly requested.

The `analyze_bug` tool requires `bug_id`, `title`, `description`,
`repo_path`, and `video_path`. The current MCP contract accepts a local MP4
path, not a browser URL or an uploaded video payload. Both repository and video
paths must be inside `MCP_ALLOWED_REPO_ROOTS`; MP4 files are limited to 100 MiB.

Worktree creation requires a clean allowlisted repository. MCP cleanup is
non-forced and refuses dirty worktrees; review or preserve local changes before
cleanup. Code-modification and test tools require an application-managed
worktree and the existing Phase 3 approvals. The approval tools use the
configured `MCP_REVIEWER_ID`, not a caller-supplied identity. Local sensitive
tools are disabled unless explicitly enabled for a trusted stdio client.

The current MCP M3/M4 path operates in manager-owned Worktrees. Do not treat
the existence of a Direct Branch execution branch or an apply target-branch
field as proof that MCP supports direct in-place branch modification. That
mode requires its own backend implementation and integration tests before
being advertised as supported.

For remote development use Streamable HTTP with a bearer token; never expose
the unauthenticated stdio transport as a network service:

```sh
export MCP_TRANSPORT=streamable-http
export MCP_AUTH_TOKEN='replace-with-a-random-secret'
export MCP_HOST=127.0.0.1
export MCP_PORT=8001
python -m app.mcp_server
```

Connect an MCP client to `http://127.0.0.1:8001/mcp` using
`Authorization: Bearer <MCP_AUTH_TOKEN>`. The server validates every tool
input, returns a typed `{success, data, error}` result, and does not expose
arbitrary shell commands or unrestricted filesystem access. See the [MCP
Python SDK 2.3.0 getting-started](https://py.sdk.modelcontextprotocol.io/get-started/)
and [transport guide](https://py.sdk.modelcontextprotocol.io/run/).