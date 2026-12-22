# Test execution sandbox design (Phase 3 M4)

## Current risk

The test runner executes repository-defined package scripts and pytest commands as a subprocess on the API/worker host. A repository test can execute arbitrary code with the worker's filesystem and process privileges. Output redaction and timeouts do not provide isolation.

## Required execution boundary

Use a dedicated, one-shot container per test category (or per test run) created by a trusted sandbox runner outside the application container.

- Run as a fixed non-root UID/GID; never use privileged mode.
- Disable networking (`--network=none`) and do not mount the Docker socket.
- Apply hard CPU, memory, PID, file-size and wall-clock limits.
- Mount the exact worktree read-only at `/workspace`; use a separate bounded writable tmpfs for `/tmp` and test outputs.
- Mount a prebuilt dependency cache read-only. Do not run package installation in the sandbox and do not mount the host package manager cache writable.
- Pass only an allowlisted environment (PATH, locale, deterministic test variables). Never pass AI, GitHub, Backlog, database, cloud or host credentials.
- Drop all Linux capabilities, enable `no-new-privileges`, use the default seccomp profile and a restrictive AppArmor/SELinux profile where available.
- Capture stdout/stderr with a byte limit; terminate the container on timeout and remove it after collecting the result.
- Validate the worktree diff before and after execution as the current runner does. The sandbox must not be able to write to the worktree.

## Docker Compose deployment

Do not mount `/var/run/docker.sock` into `api`, `worker`, or `mcp`. That socket is effectively host-root access and would defeat the isolation goal.

Preferred deployment:
1. Run a separate sandbox-runner service on a dedicated host/VM with a restricted workload API.
2. The worker submits an immutable job descriptor (worktree snapshot ID, command selected from repository metadata, resource limits).
3. The runner fetches a read-only snapshot from a controlled artifact store, starts the ephemeral container, and returns bounded logs/status.
4. Authenticate worker-to-runner with mTLS or a narrowly scoped short-lived token; the runner accepts only approved image digests and command schemas.
5. If a local Docker daemon is used, keep its socket only inside the runner trust boundary, never inside the app containers. Prefer a rootless daemon or isolated VM.

## Rollout and acceptance criteria

Keep host execution disabled in production until the sandbox runner is available. Fail closed when sandbox execution is requested but unavailable. Tests should verify network isolation, non-root identity, read-only source, no inherited secrets, resource limits, cleanup on timeout, and rejection of unapproved images/commands.

This document is a design proposal only; it does not claim that sandboxing is implemented.