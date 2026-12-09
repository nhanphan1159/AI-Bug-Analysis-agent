import hashlib
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from app.agents.fix_plan_prompts import build_fix_plan_prompt
from app.config import Settings, settings
from app.errors import InputError, ProviderError
from app.schemas.fix_plan import FixPlan, FixPlanContent, RootCauseReport
from app.services.code_intelligence import analyze_codebase
from app.services.context_builder import build_context
from app.services.llm_service import AnalysisLLM, LiteLLMService
from app.services.repository_scanner import SourceDocument
from app.services.worktree_service import WorktreeService


logger = logging.getLogger(__name__)


class FixPlanInputError(InputError):
    """The report or target worktree cannot be used to create a fix plan."""


class FixPlanningAgent:
    def __init__(
        self,
        config: Settings = settings,
        llm: AnalysisLLM | None = None,
        worktrees: WorktreeService | None = None,
    ):
        self.config = config
        self.llm = llm or LiteLLMService(config)
        self.worktrees = worktrees or WorktreeService(config.worktree_root)

    def create_fix_plan(
        self,
        bug_id: str,
        worktree_path: Path | str,
        report: RootCauseReport,
    ) -> tuple[FixPlan, Path]:
        metadata = self.worktrees.inspect_managed_worktree_by_path(
            worktree_path, bug_id
        )
        worktree = Path(metadata["worktree_path"])
        if self.worktrees.git.get_worktree_status(worktree):
            raise FixPlanInputError(
                "Fix planning requires a clean M1 worktree"
            )
        if self.worktrees.git.get_current_commit(worktree) != metadata["base_commit"]:
            raise FixPlanInputError(
                "Fix planning requires the worktree to remain at its M1 base commit"
            )

        query = "\n".join([
            report.bug_summary,
            report.expected_behavior,
            report.actual_behavior,
            *(item.description for item in report.root_cause_hypotheses),
            *report.suggested_solutions,
            *report.recommended_test_cases,
        ])
        analysis = analyze_codebase(
            worktree,
            query,
            [item.file_path for item in report.relevant_files],
            max_scan_files=self.config.max_scan_files,
            max_file_bytes=self.config.max_file_bytes,
            max_snippet_chars=self.config.max_file_chars,
            max_results=self.config.max_source_files,
        )
        self._validate_report_citations(report, analysis.source_documents)
        context = build_context(report, analysis, self.config.max_context_chars)
        report_json = json.dumps(
            report.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        draft = self.llm.generate(
            build_fix_plan_prompt(
                bug_id=bug_id,
                repository=metadata["repository"],
                worktree_path=metadata["worktree_path"],
                branch_name=metadata["branch_name"],
                source_commit=metadata["base_commit"],
                root_cause_report=json.loads(report_json),
                analysis_context=context.prompt_context,
            ),
            FixPlanContent,
            [],
        )
        self._validate_plan(
            draft,
            analysis.source_documents,
            {item.file_path for item in analysis.search_results},
        )

        status = (
            "awaiting_human_review"
            if (
                draft.root_cause_verification.status == "supported"
                and draft.root_cause_verification.confidence_level == "high"
                and draft.evidence
                and draft.files_to_modify
            )
            else "needs_review"
        )
        plan = FixPlan.model_validate({
            **draft.model_dump(mode="json"),
            "bug_id": bug_id,
            "status": status,
            "requires_human_approval": True,
            "repository": metadata["repository"],
            "worktree_path": metadata["worktree_path"],
            "branch_name": metadata["branch_name"],
            "source_commit": metadata["base_commit"],
            "root_cause_report_sha256": hashlib.sha256(
                report_json.encode("utf-8")
            ).hexdigest(),
            "generated_at": datetime.now(timezone.utc),
            "analysis_limitations": list(dict.fromkeys([
                *draft.analysis_limitations,
                *report.analysis_limitations,
                *analysis.limitations,
            ])),
        })
        artifact_path = self._save_artifact(plan, worktree)
        logger.info("Saved fix plan artifact for bug %s", bug_id)
        return plan, artifact_path

    @staticmethod
    def _validate_report_citations(
        report: RootCauseReport,
        source_documents: dict[str, SourceDocument],
    ) -> None:
        for reference in report.relevant_files:
            document = source_documents.get(reference.file_path)
            if document is None:
                raise FixPlanInputError(
                    "Root Cause Report references a file outside the scanned worktree"
                )
            lines = document.content.splitlines()
            if (
                reference.start_line > len(lines)
                or reference.end_line > len(lines)
                or reference.end_line < reference.start_line
            ):
                raise FixPlanInputError(
                    "Root Cause Report line references do not match the target worktree"
                )
            current_code = "\n".join(
                lines[reference.start_line - 1:reference.end_line]
            )
            if current_code != reference.relevant_code:
                raise FixPlanInputError(
                    "Root Cause Report code citations do not match the target worktree"
                )

    @staticmethod
    def _validate_plan(
        draft: FixPlanContent,
        source_documents: dict[str, SourceDocument],
        analyzed_paths: set[str],
    ) -> None:
        evidence_by_id = {item.evidence_id: item for item in draft.evidence}
        if len(evidence_by_id) != len(draft.evidence):
            raise ProviderError("Fix plan contains duplicate evidence IDs")
        planned_paths = [item.file_path for item in draft.files_to_modify]
        if len(set(planned_paths)) != len(planned_paths):
            raise ProviderError("Fix plan contains duplicate file changes")

        referenced_ids = list(draft.root_cause_verification.evidence_ids)
        for change in draft.files_to_modify:
            document = source_documents.get(change.file_path)
            if document is None or change.file_path not in analyzed_paths:
                raise ProviderError(
                    "Fix plan references a file outside the supplied source context"
                )
            lines = document.content.splitlines()
            if (
                change.end_line < change.start_line
                or change.end_line > len(lines)
            ):
                raise ProviderError("Fix plan contains invalid change locations")
            if any(
                evidence_id not in evidence_by_id
                for evidence_id in change.evidence_ids
            ):
                raise ProviderError("Fix plan references missing evidence")
            if not any(
                evidence_by_id[evidence_id].file_path == change.file_path
                and evidence_by_id[evidence_id].start_line <= change.end_line
                and change.start_line <= evidence_by_id[evidence_id].end_line
                for evidence_id in change.evidence_ids
            ):
                raise ProviderError(
                    "Fix plan change locations must overlap cited evidence"
                )
            referenced_ids.extend(change.evidence_ids)
        for risk in draft.regression_risks:
            referenced_ids.extend(risk.evidence_ids)
        for test in draft.test_requirements:
            referenced_ids.extend(test.evidence_ids)
        if any(evidence_id not in evidence_by_id for evidence_id in referenced_ids):
            raise ProviderError("Fix plan references missing evidence")

        for evidence in draft.evidence:
            document = source_documents.get(evidence.file_path)
            if document is None or evidence.file_path not in analyzed_paths:
                raise ProviderError(
                    "Fix plan evidence references a file outside the supplied source context"
                )
            lines = document.content.splitlines()
            if (
                evidence.start_line > len(lines)
                or evidence.end_line > len(lines)
                or evidence.end_line < evidence.start_line
            ):
                raise ProviderError("Fix plan evidence contains invalid line numbers")
            current_code = "\n".join(
                lines[evidence.start_line - 1:evidence.end_line]
            )
            if current_code != evidence.code:
                raise ProviderError(
                    "Fix plan evidence does not match the target worktree"
                )

    def _save_artifact(self, plan: FixPlan, worktree: Path) -> Path:
        directory = self.config.workspace_dir / "fix-plans"
        if directory.is_symlink():
            raise OSError("Fix plan artifact directory must not be a symlink")
        artifact_dir = directory.resolve()
        if artifact_dir == worktree or artifact_dir.is_relative_to(worktree):
            raise OSError("Fix plan artifacts must be saved outside the target worktree")
        artifact_dir.mkdir(parents=True, exist_ok=True)
        destination = artifact_dir / f"{plan.bug_id}.json"
        if destination.is_symlink():
            raise OSError("Fix plan artifact path must not be a symlink")

        temporary_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=artifact_dir,
                prefix=f".{plan.bug_id}-",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = temporary.name
                json.dump(
                    plan.model_dump(mode="json"),
                    temporary,
                    ensure_ascii=False,
                    indent=2,
                )
                temporary.write("\n")
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, destination)
        except OSError:
            if temporary_path and os.path.exists(temporary_path):
                try:
                    os.unlink(temporary_path)
                except OSError:
                    logger.warning("Could not remove temporary fix plan artifact")
            raise
        return destination
