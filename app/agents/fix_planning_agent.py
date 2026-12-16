import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app.agents.fix_plan_prompts import build_fix_plan_prompt
from app.config import Settings, settings
from app.errors import InputError, ProviderError
from app.schemas.bug_report import BugAnalysisReport, CodeReference
from app.schemas.fix_plan import (
    BusinessRuleValidation,
    FixPlan,
    FixPlanContent,
    RootCauseReportInput,
    RootCauseReportSnapshot,
)
from app.services.code_intelligence import analyze_codebase
from app.services.context_builder import build_context
from app.services.fix_artifact_store import FixArtifactStore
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
        self.artifacts = FixArtifactStore(config.workspace_dir)

    def create_fix_plan(
        self,
        bug_id: str,
        worktree_path: Path | str,
        report: RootCauseReportInput,
        workflow_id: str | None = None,
    ) -> tuple[FixPlan, Path]:
        metadata = self.worktrees.inspect_managed_worktree_by_path(
            worktree_path, bug_id
        )
        if isinstance(report, RootCauseReportSnapshot):
            if (
                report.bug_id != bug_id
                or Path(report.repository).resolve() != Path(metadata["repository"])
                or Path(report.worktree_path).resolve()
                != Path(metadata["worktree_path"])
                or report.source_commit != metadata["base_commit"]
            ):
                raise FixPlanInputError(
                    "Root Cause Report metadata does not match the managed worktree"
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

        normalized_report = self._normalize_report(report)
        query = "\n".join([
            normalized_report.bug_summary,
            normalized_report.expected_behavior,
            normalized_report.actual_behavior,
            *(item.description for item in normalized_report.root_cause_hypotheses),
            *normalized_report.suggested_solutions,
            *normalized_report.recommended_test_cases,
        ])
        analysis = analyze_codebase(
            worktree,
            query,
            [item.file_path for item in normalized_report.relevant_files],
            max_scan_files=self.config.max_scan_files,
            max_file_bytes=self.config.max_file_bytes,
            max_snippet_chars=self.config.max_file_chars,
            max_results=self.config.max_source_files,
        )
        self._validate_report_citations(
            normalized_report, analysis.source_documents
        )
        context = build_context(
            normalized_report, analysis, self.config.max_context_chars
        )
        report_json = json.dumps(
            report.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        report_hash = hashlib.sha256(report_json.encode("utf-8")).hexdigest()
        if workflow_id is not None:
            for existing_path in self.artifacts.files("fix-plans", bug_id):
                existing = FixPlan.model_validate(
                    self.artifacts.read_json(existing_path)
                )
                if existing.workflow_id != workflow_id:
                    continue
                if existing.root_cause_report_sha256 != report_hash:
                    raise FixPlanInputError(
                        "Workflow ID already has a fix plan for a different report"
                    )
                return existing, existing_path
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

        root_cause_supported = (
            draft.root_cause_verification.status == "supported"
            and draft.root_cause_verification.confidence_level == "high"
            and draft.evidence
            and draft.files_to_modify
        )
        has_blocking_questions = any(q.blocking for q in draft.unresolved_questions)
        business_rule = self._business_rule_from_report(report, draft)
        status = (
            "needs_input"
            if business_rule.status != "verified"
            else "needs_review"
            if not root_cause_supported or has_blocking_questions
            else "awaiting_human_review"
        )
        plan = FixPlan.model_validate({
            **draft.model_dump(mode="json"),
            "plan_id": str(uuid4()),
            "plan_version": 1,
            "workflow_id": workflow_id,
            "bug_id": bug_id,
            "status": status,
            "business_rule_validation": business_rule.model_dump(mode="json"),
            "requires_human_approval": True,
            "repository": metadata["repository"],
            "worktree_path": metadata["worktree_path"],
            "branch_name": metadata["branch_name"],
            "source_commit": metadata["base_commit"],
            "root_cause_report_sha256": report_hash,
            "generated_at": datetime.now(timezone.utc),
            "analysis_limitations": list(dict.fromkeys([
                *draft.analysis_limitations,
                *report.analysis_limitations,
                *analysis.limitations,
            ])),
        })
        plan, artifact_path = self._save_artifact(plan, worktree)
        logger.info("Saved fix plan artifact for bug %s", bug_id)
        return plan, artifact_path

    @staticmethod
    def _validate_report_citations(
        report: BugAnalysisReport,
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
        if (
            draft.root_cause_verification.status == "supported"
            and not draft.root_cause_verification.evidence_ids
        ):
            raise ProviderError(
                "Supported root cause verification must reference valid evidence IDs"
            )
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

    def _save_artifact(
        self, plan: FixPlan, worktree: Path
    ) -> tuple[FixPlan, Path]:
        artifact_dir = (self.config.workspace_dir / "fix-plans").resolve()
        if artifact_dir == worktree or artifact_dir.is_relative_to(worktree):
            raise OSError("Fix plan artifacts must be saved outside the target worktree")
        with self.artifacts.lock("fix-plans", plan.bug_id):
            version = max(
                (
                    int(self.artifacts.read_json(path).get("plan_version", 0))
                    for path in self.artifacts.files("fix-plans", plan.bug_id)
                ),
                default=0,
            ) + 1
            plan = plan.model_copy(update={"plan_version": version})
            if plan.business_rule_validation.status == "verified":
                plan.business_rule_validation.related_plan_version = version
            path = self.artifacts.write_json(
                "fix-plans",
                plan.bug_id,
                f"plan-v{version:03}.json",
                plan.model_dump(mode="json"),
            )
        return plan, path

    @staticmethod
    def _business_rule_from_report(
        report: RootCauseReportInput,
        draft: FixPlanContent,
    ) -> BusinessRuleValidation:
        supplied_rule = getattr(report, "business_rule", None)
        if (
            supplied_rule
            and draft.business_rule_validation.status in {"verified", "confirmed"}
            and draft.business_rule_validation.rule == supplied_rule
        ):
            return BusinessRuleValidation(
                status="verified",
                required=True,
                rule=supplied_rule,
                source="human_input",
                reviewer="analyze-request",
                confirmed_at=datetime.now(timezone.utc),
            )
        supplied_questions = getattr(report, "unresolved_questions", [])
        uncertainties = [
            *supplied_questions,
            *draft.uncertainties,
            *draft.root_cause_verification.uncertainties,
        ]
        question = next(
            (
                item for item in uncertainties
                if re.search(
                    r"\b(formula|business rule|calculation|premium|pricing|rate)\b",
                    item,
                    re.IGNORECASE,
                )
            ),
            None,
        )
        if question is None:
            question = (
                "Confirm the required business rule, or confirm that no mandatory "
                "business rule applies."
            )
        return BusinessRuleValidation(
            status="needs_input",
            required=True,
            source="report",
            clarification_question=question,
        )

    @staticmethod
    def _normalize_report(
        report: RootCauseReportInput,
    ) -> BugAnalysisReport:
        if not isinstance(report, RootCauseReportSnapshot):
            return report
        references = [
            CodeReference(
                file_path=item.file_path,
                reason=item.statement,
                start_line=item.start_line,
                end_line=item.end_line,
                relevant_code=item.code,
            )
            for item in report.evidence
        ]
        confidence = {
            "high": 0.9,
            "medium": 0.65,
            "low": 0.3,
        }[report.root_cause_verification.confidence_level]
        evidence = [
            f"{item.file_path}:{item.start_line}-{item.end_line}"
            for item in report.evidence
        ]
        return BugAnalysisReport.model_validate({
            "bug_summary": report.root_cause_verification.explanation,
            "reproduction_steps": [],
            "expected_behavior": "See the supplied acceptance criteria.",
            "actual_behavior": report.root_cause_verification.explanation,
            "framework": "unknown",
            "relevant_files": [item.model_dump(mode="json") for item in references],
            "root_cause_hypotheses": [{
                "description": report.root_cause_verification.explanation,
                "evidence": evidence or ["No source evidence was supplied."],
                "confidence": confidence,
            }],
            "suggested_solutions": report.implementation_strategy,
            "recommended_test_cases": [
                f"{item.scenario}: {item.expected_result}"
                for item in report.test_requirements
            ],
            "unresolved_questions": report.uncertainties,
            "overall_confidence": confidence,
            "video_observations": [],
            "analysis_limitations": report.analysis_limitations,
        })
