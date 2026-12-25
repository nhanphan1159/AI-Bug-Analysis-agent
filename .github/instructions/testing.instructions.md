---
applyTo: "**/*test*.*,**/tests/**"
---

# Testing instructions
- Add a regression test that fails before the fix and passes after it where practical.
- Use the repository's existing test runner and managed worktree. Do not install dependencies automatically.
- Report exact test/build/lint commands and results. Separate passed, failed, blocked, and not-run checks.
- A test pass does not replace independent diff review. Re-run relevant checks after every repair.
- Never claim test success without actual command output.
