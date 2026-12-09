import difflib
import hashlib
import logging
import os
import stat
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import uuid4

from pydantic import ValidationError

from app.agents.approval_agent import ApprovalAgent
from app.agents.code_modification_prompts import build_code_modification_prompt
from app.config import Settings, settings
from app.errors import ProviderError
from app.schemas.fix_plan import FixPlan
from app.schemas.phase3 import (
    ChangedFile,
    CodeChangeReport,
    CodePatchProposal,
)
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.git_service import GitError, GitService
from app.services.llm_service import AnalysisLLM, LiteLLMService
from app.services.worktree_service import WorktreeService
from app.services.workflow_state_machine import (
    InvalidWorkflowTransition,
    require_action,
)


logger = logging.getLogger(__name__)
MAX_PATCH_CHARS = 100_000


class CodeModificationError(RuntimeError):
    """A proposed code modification could not be applied safely."""


class CodeModificationBlockedError(CodeModificationError):
    """The plan is not eligible for code modification."""


class CodeModificationAgent:
    def __init__(
        self,
        config: Settings = settings,
        llm: AnalysisLLM | None = None,
        worktrees: WorktreeService | None = None,
        approvals: ApprovalAgent | None = None,
    ):
        self.config = config
        self.llm = llm or LiteLLMService(config)
        self.worktrees = worktrees or WorktreeService(config.worktree_root)
        self.approvals = approvals or ApprovalAgent(config, self.worktrees)
        self.git: GitService = self.worktrees.git
        self.artifacts = FixArtifactStore(config.workspace_dir)

    def modify(
        self,
        bug_id: str,
        plan_id: str,
        worktree_path: Path | str,
    ) -> CodeChangeReport:
        plan_path = self.artifacts.plan_path(bug_id, plan_id)
        plan = FixPlan.model_validate(self.artifacts.read_json(plan_path))
        latest_plan = FixPlan.model_validate(
            self.artifacts.read_json(self.artifacts.latest_plan_path(bug_id))
        )
        if latest_plan.plan_id != plan.plan_id:
            raise CodeModificationBlockedError("Fix plan is stale")
        if plan.bug_id != bug_id or plan.plan_id != plan_id:
            raise CodeModificationBlockedError(
                "Fix plan does not belong to the requested bug"
            )
        metadata = self.worktrees.inspect_managed_worktree_by_path(
            worktree_path, bug_id
        )
        worktree = Path(metadata["worktree_path"])
        try:
            self.artifacts.ensure_outside(worktree)
        except ArtifactStoreError as exc:
            raise CodeModificationBlockedError(
                "Code change artifacts must be saved outside the worktree"
            ) from exc
        if (
            Path(plan.worktree_path).resolve() != worktree
            or plan.repository != metadata["repository"]
            or plan.branch_name != metadata["branch_name"]
            or plan.source_commit != metadata["base_commit"]
        ):
            raise CodeModificationBlockedError(
                "Fix plan does not match the managed worktree"
            )
        if self.git.get_current_commit(worktree) != plan.source_commit:
            raise CodeModificationBlockedError("Fix plan is stale")
        if self.git.get_worktree_status(worktree):
            raise CodeModificationBlockedError(
                "Code modification requires a clean worktree"
            )
        if plan.business_rule_validation.status != "verified":
            raise CodeModificationBlockedError(
                "A verified business rule is required before code modification"
            )
        if not plan.files_to_modify:
            raise CodeModificationBlockedError(
                "Approved fix plan does not authorize file changes"
            )
        approval = self.approvals.get_plan_approval(plan)
        if (
            approval is None
            or not approval.valid
            or approval.decision != "approved"
        ):
            raise CodeModificationBlockedError(
                "Fix plan has not been approved by a human"
            )
        try:
            require_action("plan_approved", "modify")
        except InvalidWorkflowTransition as exc:
            raise CodeModificationBlockedError(str(exc)) from exc

        allowed_paths = {change.file_path for change in plan.files_to_modify}
        source_bytes = {
            path: self._read_approved_file(worktree, path)
            for path in sorted(allowed_paths)
        }
        source_text = {
            path: content.decode("utf-8")
            for path, content in source_bytes.items()
        }
        proposal = self.llm.generate(
            build_code_modification_prompt(
                plan.model_dump(mode="json"),
                plan.business_rule_validation.rule or "",
                source_text,
            ),
            CodePatchProposal,
            [],
        )
        replacements = self._validate_and_apply_edits(
            proposal, allowed_paths, source_text
        )
        patch = self._make_patch(source_text, replacements)
        if not patch or len(patch) > MAX_PATCH_CHARS:
            raise CodeModificationError("Generated patch is empty or too large")

        code_change_id = str(uuid4())
        patch_path = self.artifacts.write_text(
            "code-changes",
            bug_id,
            f"patch-{code_change_id}.diff",
            patch,
        )
        commit = self.git.get_current_commit(worktree)
        diff_before = self.git.get_diff(worktree)
        if diff_before:
            raise CodeModificationBlockedError(
                "Worktree already contains changes not covered by the plan"
            )
        report_name = f"change-{code_change_id}.json"
        report_path = self.artifacts.artifact_path(
            "code-changes", bug_id, report_name
        )
        try:
            self._write_replacements(worktree, replacements)
            diff_after = self.git.get_diff(worktree)
            changed_paths = self.git.get_changed_paths(worktree)
            if changed_paths != set(replacements):
                raise CodeModificationError(
                    "Applied changes exceeded the approved file scope"
                )
            after_commit = self.git.get_current_commit(worktree)
            report = CodeChangeReport(
                code_change_id=code_change_id,
                bug_id=bug_id,
                plan_id=plan.plan_id,
                plan_version=plan.plan_version,
                test_only=plan.business_rule_validation.test_only,
                status="applied",
                summary=proposal.summary,
                commit_before=commit,
                commit_after=after_commit,
                diff_before_sha256=hashlib.sha256(
                    diff_before.encode("utf-8")
                ).hexdigest(),
                diff_before=diff_before,
                diff_sha256=hashlib.sha256(diff_after.encode("utf-8")).hexdigest(),
                diff=diff_after,
                changed_files=[
                    ChangedFile(
                        file_path=path,
                        before_sha256=hashlib.sha256(source_bytes[path]).hexdigest(),
                        after_sha256=hashlib.sha256(
                            replacements[path].encode("utf-8")
                        ).hexdigest(),
                    )
                    for path in sorted(replacements)
                ],
                patch_path=str(patch_path),
                report_path=str(report_path),
                generated_at=datetime.now(timezone.utc),
            )
            self.artifacts.write_json(
                "code-changes",
                bug_id,
                report_name,
                report.model_dump(mode="json"),
            )
            return report
        except (
            OSError,
            ArtifactStoreError,
            CodeModificationError,
            GitError,
            ProviderError,
            ValidationError,
        ) as exc:
            self._rollback(worktree, source_bytes)
            if isinstance(exc, (CodeModificationError, ArtifactStoreError)):
                raise
            logger.error("Code modification failed (%s)", type(exc).__name__)
            raise CodeModificationError(
                "Patch application failed; original files were restored"
            ) from exc

    def _read_approved_file(self, worktree: Path, file_path: str) -> bytes:
        safe_path = self._safe_path(worktree, file_path)
        if not self.git.is_tracked_file(worktree, file_path):
            raise CodeModificationBlockedError(
                "Plan references a file that is not tracked by Git"
            )
        if not safe_path.is_file():
            raise CodeModificationBlockedError(
                "Plan references a source file that does not exist"
            )
        if safe_path.stat().st_size > self.config.max_file_bytes:
            raise CodeModificationBlockedError(
                "Plan references a source file that exceeds the configured size limit"
            )
        try:
            content = safe_path.read_bytes()
            content.decode("utf-8")
            return content
        except (OSError, UnicodeDecodeError) as exc:
            raise CodeModificationBlockedError(
                "Plan source file could not be read as UTF-8"
            ) from exc

    @staticmethod
    def _safe_path(worktree: Path, file_path: str) -> Path:
        if "\\" in file_path:
            raise CodeModificationBlockedError("Unsafe source path")
        if any(part in {"", ".", ".."} for part in file_path.split("/")):
            raise CodeModificationBlockedError("Unsafe source path")
        relative = PurePosixPath(file_path)
        if relative.is_absolute() or any(
            part in {"", ".", ".."} for part in relative.parts
        ):
            raise CodeModificationBlockedError("Unsafe source path")
        candidate = worktree.joinpath(*relative.parts)
        current = worktree
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise CodeModificationBlockedError(
                    "Symlink source paths are not permitted"
                )
        try:
            candidate.resolve(strict=True).relative_to(worktree.resolve())
        except (OSError, RuntimeError, ValueError) as exc:
            raise CodeModificationBlockedError(
                "Source path must remain inside the managed worktree"
            ) from exc
        return candidate

    @classmethod
    def _validate_and_apply_edits(
        cls,
        proposal: CodePatchProposal,
        allowed_paths: set[str],
        source_text: dict[str, str],
    ) -> dict[str, str]:
        spans: dict[str, list[tuple[int, int, str]]] = {}
        seen: set[tuple[str, str]] = set()
        for edit in proposal.edits:
            if edit.file_path not in allowed_paths:
                raise CodeModificationBlockedError(
                    "Generated patch references a file outside the approved scope"
                )
            key = (edit.file_path, edit.before_text)
            if key in seen:
                raise CodeModificationError(
                    "Generated patch contains duplicate edits"
                )
            seen.add(key)
            source = source_text[edit.file_path]
            start = source.find(edit.before_text)
            if start < 0 or source.find(edit.before_text, start + 1) >= 0:
                raise CodeModificationError(
                    "Patch context is missing or not unique in the source file"
                )
            end = start + len(edit.before_text)
            if any(
                start < previous_end and previous_start < end
                for previous_start, previous_end, _ in spans.get(edit.file_path, [])
            ):
                raise CodeModificationError(
                    "Generated patch contains overlapping edits"
                )
            spans.setdefault(edit.file_path, []).append(
                (start, end, edit.after_text)
            )

        replacements: dict[str, str] = {}
        for file_path, edits in spans.items():
            content = source_text[file_path]
            for start, end, after_text in sorted(edits, reverse=True):
                content = content[:start] + after_text + content[end:]
            if content == source_text[file_path]:
                raise CodeModificationError("Generated patch does not change source")
            replacements[file_path] = content
        return replacements

    @staticmethod
    def _make_patch(
        originals: dict[str, str], replacements: dict[str, str]
    ) -> str:
        chunks = []
        for path in sorted(replacements):
            chunks.extend(difflib.unified_diff(
                originals[path].splitlines(keepends=True),
                replacements[path].splitlines(keepends=True),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
            ))
        return "".join(chunks)

    @classmethod
    def _write_replacements(
        cls, worktree: Path, replacements: dict[str, str]
    ) -> None:
        for file_path, content in replacements.items():
            path = cls._safe_path(worktree, file_path)
            mode = stat.S_IMODE(path.stat().st_mode)
            temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
            if temporary.exists() or temporary.is_symlink():
                raise CodeModificationError("Temporary patch path already exists")
            try:
                temporary.write_bytes(content.encode("utf-8"))
                os.chmod(temporary, mode)
                os.replace(temporary, path)
            except OSError:
                if temporary.exists():
                    try:
                        temporary.unlink()
                    except OSError:
                        logger.warning("Could not remove temporary source file")
                raise

    @classmethod
    def _rollback(
        cls, worktree: Path, originals: dict[str, bytes]
    ) -> None:
        try:
            for file_path, content in originals.items():
                path = cls._safe_path(worktree, file_path)
                path.write_bytes(content)
        except (OSError, CodeModificationError) as exc:
            logger.critical(
                "Could not roll back code modification (%s)", type(exc).__name__
            )
            raise CodeModificationError(
                "Patch application failed and rollback was unsuccessful"
            ) from exc
