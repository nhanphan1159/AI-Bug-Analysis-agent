---
applyTo: "**/*"
---

# Git workflow
- Inspect `git status`, branch, and diff before any work. Preserve unrelated developer changes.
- Create/use a local feature branch based on the local `develop` branch. Never fetch, pull, push, or otherwise synchronize with a remote during this task.
- Use or create an isolated managed worktree based on the accepted plan; never edit the original working branch for a fix.
- Do not run destructive cleanup/reset/checkout commands over unreviewed changes.
- Keep all execution local. Never call GitHub APIs or CI/CD, commit unless explicitly requested, push, merge, create a PR, or deploy. Do not apply a patch to the original repository.
- Keep credentials out of files, logs, agent messages, and command history.
