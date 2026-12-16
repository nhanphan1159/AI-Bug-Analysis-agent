import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.agents.approval_agent import ApprovalAgent
from app.config import Settings, settings
from app.schemas.fix_plan import FixPlan
from app.schemas.phase3 import (
    CheckStatus,
    CodeChangeReport,
    OverallTestStatus,
    TestExecution,
    TestReport,
)
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.git_service import GitError
from app.services.worktree_service import WorktreeService
from app.services.workflow_state_machine import (
    InvalidWorkflowTransition,
    require_action,
)


logger = logging.getLogger(__name__)
_SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD)", re.IGNORECASE)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b(api[_-]?key|token|secret|password)\b(\s*[:=]\s*)([^\s,;]+)"
)


class TestRunnerError(RuntimeError):
    """A test run cannot be safely started or reported."""


class TestingAgent:
    def __init__(
        self,
        config: Settings = settings,
        worktrees: WorktreeService | None = None,
        approvals: ApprovalAgent | None = None,
    ):
        self.config = config
        self.worktrees = worktrees or WorktreeService(config.worktree_root)
        self.approvals = approvals or ApprovalAgent(config, self.worktrees)
        self.artifacts = FixArtifactStore(config.workspace_dir)

    def run(
        self,
        bug_id: str,
        plan_id: str,
        worktree_path: Path | str,
        require_plan_approval: bool = True,
    ) -> TestReport:
        plan = self._load_plan(bug_id, plan_id)
        if require_plan_approval:
            approval = self.approvals.get_plan_approval(plan)
            if (
                approval is None
                or not approval.valid
                or approval.decision != "approved"
            ):
                raise TestRunnerError("Testing requires an approved fix plan")
        try:
            change_path = self.artifacts.latest_report_path(
                "code-changes", bug_id
            )
            change = CodeChangeReport.model_validate(
                self.artifacts.read_json(change_path)
            )
        except ArtifactStoreError as exc:
            raise TestRunnerError("No code change report is available") from exc
        if (
            change.plan_id != plan.plan_id
            or change.status != "applied"
            or change.test_only != plan.business_rule_validation.test_only
        ):
            raise TestRunnerError("Code change belongs to a different fix plan")

        metadata = self.worktrees.inspect_managed_worktree_by_path(
            worktree_path, bug_id
        )
        worktree = Path(metadata["worktree_path"])
        try:
            self.artifacts.ensure_outside(worktree)
        except ArtifactStoreError as exc:
            raise TestRunnerError(
                "Test artifacts must be saved outside the worktree"
            ) from exc
        if (
            Path(plan.worktree_path).resolve() != worktree
            or metadata["base_commit"] != plan.source_commit
            or self.worktrees.git.get_current_commit(worktree) != plan.source_commit
        ):
            raise TestRunnerError("Plan or worktree is stale")
        current_diff = self.worktrees.git.get_diff(worktree)
        current_hash = hashlib.sha256(current_diff.encode("utf-8")).hexdigest()
        expected_paths = {item.file_path for item in change.changed_files}
        status_lines = self.worktrees.git.get_worktree_status(
            worktree
        ).splitlines()
        if (
            any(line[:2] != " M" for line in status_lines)
            or {line[3:] for line in status_lines} != expected_paths
        ):
            raise TestRunnerError(
                "Worktree contains staged, untracked, or out-of-scope changes"
            )
        if (
            current_hash != change.diff_sha256
            or self.worktrees.git.get_changed_paths(worktree)
            != expected_paths
        ):
            raise TestRunnerError("Worktree changed after code modification")
        try:
            require_action("code_modified", "run_tests")
        except InvalidWorkflowTransition as exc:
            raise TestRunnerError(str(exc)) from exc

        commands, required_categories, notes = self._detect_commands(
            worktree, plan
        )
        executions: list[TestExecution] = []
        logs: list[str] = []
        linked_node_modules = self._link_node_modules(
            Path(metadata["repository"]), worktree
        )
        try:
            for category in ("build", "unit", "integration", "regression", "lint"):
                command = commands.get(category)
                if command is None:
                    status: CheckStatus = "not_run"
                    reason = notes.get(category, "No configured command was found")
                    execution = TestExecution(
                        category=category,
                        command=[],
                        status=status,
                        duration_seconds=0,
                        reason=reason,
                    )
                else:
                    execution = self._execute(category, command, worktree)
                executions.append(execution)
                logs.append(
                    f"[{category}] {execution.status}: "
                    f"{execution.reason or ' '.join(execution.command)}\n"
                    f"{execution.output_excerpt}"
                )
        finally:
            if linked_node_modules is not None and linked_node_modules.is_symlink():
                try:
                    linked_node_modules.unlink()
                except OSError:
                    logger.warning("Could not remove temporary node_modules symlink")

        diff_after_tests = self.worktrees.git.get_diff(worktree)
        status_after_tests = self.worktrees.git.get_worktree_status(
            worktree
        ).splitlines()
        worktree_changed = (
            diff_after_tests != current_diff
            or any(line[:2] != " M" for line in status_after_tests)
            or {line[3:] for line in status_after_tests} != expected_paths
        )
        execution_by_category = {
            item.category: item for item in executions
        }
        required_failures = [
            category
            for category in required_categories
            if execution_by_category[category].status != "passed"
        ]
        failed_tests = [
            f"{item.category}: {item.reason or 'command failed'}"
            for item in executions
            if item.status in {"failed", "error", "timed_out"}
        ]
        skipped_tests = [
            f"{item.category}: {item.reason}"
            for item in executions
            if item.status in {"not_run", "blocked"}
        ]
        if worktree_changed:
            skipped_tests.append(
                "Worktree changed during test execution; final approval is blocked."
            )
        overall = self._overall_status(
            executions, required_categories, required_failures, worktree_changed
        )

        test_run_id = str(uuid4())
        now = datetime.now(timezone.utc)
        logs_path = self.artifacts.write_text(
            "tests",
            bug_id,
            f"logs-{test_run_id}.log",
            self._redact("\n\n".join(logs)),
        )
        category_status = {
            item.category: item.status for item in executions
        }
        report_path = self.artifacts.artifact_path(
            "tests", bug_id, f"report-{test_run_id}.json"
        )
        report = TestReport(
            test_run_id=test_run_id,
            bug_id=bug_id,
            plan_id=plan.plan_id,
            code_change_id=change.code_change_id,
            plan_version=plan.plan_version,
            test_only=plan.business_rule_validation.test_only,
            diff_sha256=current_hash,
            commit_before=change.commit_before,
            commit_after=change.commit_after,
            build_status=category_status["build"],
            unit_test_status=category_status["unit"],
            integration_test_status=category_status["integration"],
            regression_test_status=category_status["regression"],
            failed_tests=failed_tests,
            skipped_tests=skipped_tests,
            executions=executions,
            logs_path=str(logs_path),
            generated_at=now,
            overall_status=overall,
        )
        self.artifacts.write_json(
            "tests",
            bug_id,
            report_path.name,
            report.model_dump(mode="json"),
        )
        logger.info(
            "Test run %s completed with status %s",
            test_run_id,
            report.overall_status,
        )
        return report

    @staticmethod
    def _overall_status(
        executions: list[TestExecution],
        required_categories: set[str],
        required_failures: list[str],
        worktree_changed: bool,
    ) -> OverallTestStatus:
        if worktree_changed:
            return "blocked"
        statuses = {item.status for item in executions}
        if "failed" in statuses:
            return "failed"
        if "timed_out" in statuses:
            return "timed_out"
        if "error" in statuses:
            return "error"
        if "blocked" in statuses:
            return "blocked"
        if required_failures:
            return "not_run"
        required_test_categories = required_categories & {
            "unit", "integration", "regression"
        }
        if not required_test_categories or not any(
            item.category in required_test_categories
            and item.status == "passed"
            for item in executions
        ):
            return "not_run"
        return "passed"

    def _load_plan(self, bug_id: str, plan_id: str) -> FixPlan:
        try:
            plan_path = self.artifacts.plan_path(bug_id, plan_id)
            latest = FixPlan.model_validate(
                self.artifacts.read_json(
                    self.artifacts.latest_plan_path(bug_id)
                )
            )
            plan = FixPlan.model_validate(
                self.artifacts.read_json(plan_path)
            )
        except ArtifactStoreError as exc:
            raise TestRunnerError("Fix plan does not exist") from exc
        if latest.plan_id != plan.plan_id:
            raise TestRunnerError("Fix plan is stale")
        return plan

    def _detect_commands(
        self, worktree: Path, plan: FixPlan
    ) -> tuple[dict[str, list[str]], set[str], dict[str, str]]:
        commands: dict[str, list[str]] = {}
        notes: dict[str, str] = {}
        required: set[str] = set()
        required.update(
            requirement.test_type
            for requirement in plan.test_requirements
            if requirement.test_type in {"unit", "integration", "regression"}
        )
        if any(
            requirement.test_type == "manual"
            for requirement in plan.test_requirements
        ):
            required.add("regression")
            notes["regression"] = (
                "A required manual test must be completed by a human"
            )
        package_file = worktree / "package.json"
        if package_file.is_file() and not package_file.is_symlink():
            try:
                package = json.loads(package_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                required.add("build")
                notes["build"] = "package.json is invalid"
                return commands, required, notes
            scripts = package.get("scripts")
            if not isinstance(scripts, dict):
                scripts = {}
            manager = self._package_manager(worktree, package)
            script_categories = {
                "build": ("build",),
                "unit": ("test:unit", "test"),
                "integration": ("test:integration",),
                "regression": ("test:regression",),
                "lint": ("lint",),
            }
            for category, candidates in script_categories.items():
                script = next(
                    (
                        name for name in candidates
                        if isinstance(scripts.get(name), str)
                    ),
                    None,
                )
                if script is None:
                    notes[category] = (
                        "No matching package.json script is configured"
                    )
                    continue
                if manager is None or shutil.which(manager) is None:
                    notes[category] = (
                        "Configured package manager is unavailable; dependencies "
                        "were not installed"
                    )
                    if category != "lint":
                        required.add(category)
                    continue
                commands[category] = [manager, "run", script]
                if category != "lint":
                    required.add(category)
        else:
            pytest_config = (worktree / "pytest.ini").is_file()
            pyproject = worktree / "pyproject.toml"
            if not pytest_config and pyproject.is_file():
                try:
                    pytest_config = "[tool.pytest" in pyproject.read_text(
                        encoding="utf-8"
                    )
                except (OSError, UnicodeDecodeError):
                    notes["unit"] = "pyproject.toml could not be read"
                    required.add("unit")
            if pytest_config:
                commands["unit"] = [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                ]
                required.add("unit")
                notes.setdefault("build", "No build command is configured")
                notes.setdefault(
                    "integration",
                    "No separate integration test command is configured",
                )
                notes.setdefault(
                    "regression",
                    "No separate regression test command is configured",
                )
                notes.setdefault("lint", "No lint command is configured")
            else:
                notes.update({
                    category: notes.get(
                        category, "No supported test configuration was detected"
                    )
                    for category in (
                        "build", "unit", "integration", "regression", "lint"
                    )
                })
        for category in required:
            if category not in commands:
                notes.setdefault(
                    category,
                    f"A required {category} test command is not configured",
                )
        return commands, required, notes

    @staticmethod
    def _package_manager(worktree: Path, package: dict) -> str | None:
        package_manager = package.get("packageManager")
        if isinstance(package_manager, str):
            name = package_manager.split("@", 1)[0]
            if name in {"npm", "pnpm", "yarn", "bun"}:
                return name
            return None
        for lockfile, manager in (
            ("pnpm-lock.yaml", "pnpm"),
            ("yarn.lock", "yarn"),
            ("bun.lockb", "bun"),
            ("package-lock.json", "npm"),
        ):
            if (worktree / lockfile).is_file():
                return manager
        return "npm"

    def _execute(
        self, category: str, command: list[str], worktree: Path
    ) -> TestExecution:
        started = time.monotonic()
        output = bytearray()
        truncated = False
        output_limit = self.config.max_test_output_chars
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GIT_") and not _SECRET_NAME.search(key)
        }
        env["CI"] = "true"
        env["PYTHONDONTWRITEBYTECODE"] = "1"

        try:
            process = subprocess.Popen(
                command,
                cwd=worktree,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except FileNotFoundError:
            return TestExecution(
                category=category,
                command=command,
                status="not_run",
                duration_seconds=time.monotonic() - started,
                reason="Configured command executable is unavailable",
            )
        except OSError as exc:
            return TestExecution(
                category=category,
                command=command,
                status="error",
                duration_seconds=time.monotonic() - started,
                reason=f"Command could not be started ({type(exc).__name__})",
            )

        def capture_output() -> None:
            nonlocal truncated
            assert process.stdout is not None
            while True:
                chunk = process.stdout.read(8192)
                if not chunk:
                    return
                remaining = output_limit - len(output)
                if remaining > 0:
                    output.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    truncated = True

        reader = threading.Thread(target=capture_output, daemon=True)
        reader.start()
        status: CheckStatus
        reason = None
        try:
            exit_code = process.wait(timeout=self.config.test_timeout_seconds)
            status = "passed" if exit_code == 0 else "failed"
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                logger.debug("Test command exited before timeout termination")
            process.wait()
            exit_code = process.returncode
            status = "timed_out"
            reason = (
                f"Command exceeded {self.config.test_timeout_seconds} seconds"
            )
        reader.join(timeout=5)
        text = output.decode("utf-8", errors="replace")
        if truncated:
            text += "\n[output truncated]"
        return TestExecution(
            category=category,
            command=command,
            status=status,
            exit_code=exit_code,
            duration_seconds=max(0, time.monotonic() - started),
            output_excerpt=self._redact(text),
            reason=reason,
        )

    @staticmethod
    def _link_node_modules(repository: Path, worktree: Path) -> Path | None:
        """Temporarily expose repository node_modules in an isolated worktree."""
        source = repository / "node_modules"
        target = worktree / "node_modules"
        if not source.is_dir() or target.exists() or target.is_symlink():
            return None
        try:
            target.symlink_to(source, target_is_directory=True)
        except OSError:
            return None
        return target

    @staticmethod
    def _redact(value: str) -> str:
        result = _SECRET_ASSIGNMENT.sub(r"\1\2[REDACTED]", value)
        for name, secret in os.environ.items():
            if _SECRET_NAME.search(name) and len(secret) >= 4:
                result = result.replace(secret, "[REDACTED]")
        return result
