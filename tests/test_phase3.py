import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.agents.approval_agent import ApprovalAgent, ApprovalError
from app.agents.code_modification_agent import (
    CodeModificationAgent,
    CodeModificationBlockedError,
    CodeModificationError,
)
from app.agents.fix_planning_agent import FixPlanningAgent
from app.agents.testing_agent import (
    TestRunnerError as Phase3TestRunnerError,
    TestingAgent as Phase3TestingAgent,
)
from app.config import Settings
from app.errors import ProviderError
from app.schemas.bug_report import BugAnalysisReport
from app.schemas.fix_plan import FixPlanContent
from app.schemas.fix_plan import FixPlan, TestRequirement as RegressionRequirement
from app.schemas.phase3 import (
    ApprovalDecisionRequest,
    BusinessRuleInputRequest,
    CodePatchProposal,
    TestExecution as Phase3TestExecution,
)
from app.schemas.github import CreatePullRequestRequest
from app.api import fix_plan_routes, phase3_routes
from app.main import app
from app.services.fix_artifact_store import FixArtifactStore
from app.services.fix_plan_workflow import FixPlanWorkflowService
from app.services.phase3_workflow import Phase3WorkflowService
from app.services.pull_request_workflow import (
    PullRequestService,
    PullRequestWorkflowError,
)
from app.services.worktree_service import WorktreeService
from app.integrations.github import GitHubAPIError, GitHubPermissionError


SOURCE = (
    'import { useState } from "react";\n'
    "export default function App() {\n"
    "  const [amount, setAmount] = useState(1000);\n"
    "  const [premium, setPremium] = useState(100);\n"
    "  const handleSubmit = () => {\n"
    "    setAmount(Number(amount) + 100);\n"
    "  };\n"
    "  return <p>{premium}</p>;\n"
    "}\n"
)


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    ).stdout.strip()


class PlanningLLM:
    def __init__(self, test_type="unit"):
        self.test_type = test_type

    def generate(self, prompt, output_schema, frames):
        assert output_schema is FixPlanContent
        assert frames == []
        code = "\n".join(SOURCE.splitlines()[5:7])
        return output_schema.model_validate({
            "root_cause_verification": {
                "status": "supported",
                "confidence_level": "high",
                "explanation": "Submit updates amount but leaves premium unchanged.",
                "evidence_ids": ["ev-submit"],
                "uncertainties": [
                    "The premium formula requires product clarification."
                ],
            },
            "evidence": [{
                "evidence_id": "ev-submit",
                "file_path": "src/App.jsx",
                "start_line": 6,
                "end_line": 7,
                "statement": "The handler updates amount but not premium.",
                "code": code,
            }],
            "files_to_modify": [{
                "file_path": "src/App.jsx",
                "start_line": 5,
                "end_line": 7,
                "reason": "The submit handler does not update premium.",
                "proposed_changes": ["Apply the human-confirmed formula."],
                "evidence_ids": ["ev-submit"],
            }],
            "implementation_strategy": [
                "Use only the confirmed premium calculation rule."
            ],
            "risk_level": "medium",
            "regression_risks": [{
                "risk": "An assumed formula could set the wrong premium.",
                "likelihood": "high",
                "mitigation": "Require human confirmation before implementation.",
                "evidence_ids": ["ev-submit"],
            }],
            "test_requirements": [{
                "scenario": "Submit an amount using the approved rule.",
                "test_type": self.test_type,
                "expected_result": "The premium matches the approved result.",
                "evidence_ids": ["ev-submit"],
            }],
            "acceptance_criteria": [
                "The premium matches the confirmed formula."
            ],
            "complexity": "low",
            "complexity_rationale": "One handler is in scope.",
            "uncertainties": [
                "The exact premium calculation formula is unknown."
            ],
            "analysis_limitations": [],
        })


class ModificationLLM:
    def __init__(self, path="src/App.jsx", before_text=None, after_text=None):
        self.path = path
        self.before_text = before_text or "    setAmount(Number(amount) + 100);"
        self.after_text = after_text or (
            self.before_text
            + "\n    setPremium((Number(amount) + 100) * 0.1);"
        )
        self.calls = 0

    def generate(self, prompt, output_schema, frames):
        self.calls += 1
        assert output_schema is CodePatchProposal
        assert frames == []
        return output_schema.model_validate({
            "summary": "Update premium with the test-only rule.",
            "edits": [{
                "file_path": self.path,
                "before_text": self.before_text,
                "after_text": self.after_text,
            }],
        })


@pytest.fixture
def phase3_context(tmp_path):
    repository = tmp_path / "source-repo"
    repository.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(repository)],
        check=True,
        capture_output=True,
    )
    _git(repository, "config", "user.name", "Phase 3 Test")
    _git(repository, "config", "user.email", "phase3-test@example.invalid")
    source_path = repository / "src" / "App.jsx"
    source_path.parent.mkdir()
    source_path.write_text(SOURCE, encoding="utf-8")
    (repository / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    test_dir = repository / "tests"
    test_dir.mkdir()
    (test_dir / "test_premium.py").write_text(
        "from pathlib import Path\n\n"
        "def test_submit_updates_premium():\n"
        "    source = Path('src/App.jsx').read_text(encoding='utf-8')\n"
        "    assert 'setPremium((Number(amount) + 100) * 0.1)' in source\n",
        encoding="utf-8",
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "initial source")
    worktrees = WorktreeService(tmp_path / "managed-worktrees")
    created = worktrees.create_worktree("insurance-premium", repository)
    worktree = Path(created["worktree_path"])
    report = BugAnalysisReport.model_validate({
        "bug_summary": "Premium is stale after submission.",
        "reproduction_steps": ["Submit the calculator form."],
        "expected_behavior": "Premium follows the approved calculation rule.",
        "actual_behavior": "Amount changes and premium remains unchanged.",
        "framework": "react",
        "relevant_files": [{
            "file_path": "src/App.jsx",
            "reason": "Contains submit handler and premium state.",
            "start_line": 3,
            "end_line": 8,
            "relevant_code": "\n".join(SOURCE.splitlines()[2:8]),
        }],
        "root_cause_hypotheses": [{
            "description": "Submit updates amount but not premium.",
            "evidence": ["src/App.jsx:6"],
            "confidence": 0.9,
        }],
        "suggested_solutions": ["Use the confirmed premium rule."],
        "recommended_test_cases": ["Submit and verify both values."],
        "unresolved_questions": [
            "What is the approved premium formula?"
        ],
        "overall_confidence": 0.8,
        "video_observations": [],
        "analysis_limitations": [],
    })
    config = Settings(
        _env_file=None,
        workspace_dir=tmp_path / "workspace",
        worktree_root=tmp_path / "managed-worktrees",
        test_timeout_seconds=20,
    )
    initial_plan, _ = FixPlanningAgent(
        config, PlanningLLM(), worktrees
    ).create_fix_plan("insurance-premium", worktree, report)
    return {
        "repository": repository,
        "worktree": worktree,
        "worktrees": worktrees,
        "config": config,
        "initial_plan": initial_plan,
        "source_path": source_path,
    }


def _reviewed_plan(context, test_only=True):
    config = context["config"]
    worktrees = context["worktrees"]
    initial = context["initial_plan"]
    revised = FixPlanWorkflowService(
        config, worktrees
    ).provide_business_rule(
        "insurance-premium",
        initial.plan_id,
        BusinessRuleInputRequest(
            rule=(
                "TEST ONLY: premium equals 10% of the submitted amount."
                if test_only
                else "Premium equals 10% of the submitted amount."
            ),
            reviewer="phase3-test-reviewer",
            test_only=test_only,
        ),
    )
    ApprovalAgent(config, worktrees).record_decision(
        ApprovalDecisionRequest(
            bug_id="insurance-premium",
            plan_id=revised.plan_id,
            plan_version=revised.plan_version,
            stage="plan",
            decision="approved",
            reviewer="phase3-test-reviewer",
        )
    )
    return revised


class FakeGitHubClient:
    def __init__(
        self, base_sha, *, failure=None, ci_conclusion="success", existing=False
    ):
        self.base_sha = base_sha
        self.failure = failure
        self.ci_conclusion = ci_conclusion
        self.existing = existing
        self.tree_entries = []
        self.blobs_created = 0
        self.pull_requests_created = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def get_repository(self, _repository):
        return {"permissions": {"push": self.failure != "permission"}}

    def get_branch(self, _repository, _branch):
        return {"commit": {"sha": self.base_sha}}

    def get_commit(self, _repository, _sha):
        return {"commit": {"tree": {"sha": "d" * 40}}}

    def _create_blob(self, _repository, content):
        self.blobs_created += 1
        return {"sha": hashlib.sha1(content).hexdigest()}

    def _create_tree(self, _repository, base_tree, entries):
        assert base_tree == "d" * 40
        self.tree_entries = entries
        return {"sha": "e" * 40}

    def _create_commit(self, _repository, **kwargs):
        assert kwargs["parent"] == self.base_sha
        return {"sha": "f" * 40, "parents": [{"sha": self.base_sha}]}

    def _create_branch_ref(self, _repository, branch, sha):
        assert branch == "fix/insurance-premium"
        assert sha == "f" * 40
        return {}

    def compare_commits(self, _repository, _base, _head):
        return {
            "files": [
                {"filename": entry["path"], "sha": entry["sha"]}
                for entry in self.tree_entries
            ]
        }

    def create_pull_request(self, *_args, **_kwargs):
        if self.failure == "timeout":
            raise GitHubAPIError("GitHub API request timed out")
        self.pull_requests_created += 1
        return {
            "id": 101,
            "number": 12,
            "html_url": "https://github.com/acme/source-repo/pull/12",
        }

    def get_ci_status(self, _repository, _commit):
        return {
            "check_runs": {
                "check_runs": [{
                    "name": "tests",
                    "status": "completed",
                    "conclusion": self.ci_conclusion,
                }]
            },
            "commit_status": {"statuses": []},
        }


def _approved_publication_context(context, *, approve=True):
    plan = _reviewed_plan(context, test_only=False)
    change = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    ).modify("insurance-premium", plan.plan_id, context["worktree"])
    test_report = Phase3TestingAgent(
        context["config"], context["worktrees"]
    ).run("insurance-premium", plan.plan_id, context["worktree"])
    assert test_report.overall_status == "passed"
    if approve:
        ApprovalAgent(
            context["config"], context["worktrees"]
        ).record_decision(
            ApprovalDecisionRequest(
                bug_id="insurance-premium",
                plan_id=plan.plan_id,
                plan_version=plan.plan_version,
                stage="final",
                decision="approved",
                reviewer="publication-reviewer",
                diff_sha256=change.diff_sha256,
            )
        )
    _git(
        context["repository"],
        "remote",
        "add",
        "origin",
        "https://github.com/acme/source-repo.git",
    )
    request = CreatePullRequestRequest(
        bug_id="insurance-premium",
        plan_id=plan.plan_id,
        worktree_path=str(context["worktree"]),
        repository="acme/source-repo",
        base_branch="main",
    )
    return plan, change, test_report, request


def test_pull_request_requires_valid_final_approval(phase3_context):
    context = phase3_context
    plan, _, _, request = _approved_publication_context(context, approve=False)
    client = FakeGitHubClient(plan.source_commit)
    service = PullRequestService(
        context["config"], github_client_factory=lambda _config: client
    )

    with pytest.raises(PullRequestWorkflowError, match="final M5 approval"):
        service.create_pull_request(request)
    assert client.blobs_created == 0


def test_pull_request_publishes_exact_approved_diff_and_is_idempotent(
    phase3_context,
):
    context = phase3_context
    plan, change, test_report, request = _approved_publication_context(context)
    client = FakeGitHubClient(plan.source_commit)
    service = PullRequestService(
        context["config"], github_client_factory=lambda _config: client
    )

    report = service.create_pull_request(request)
    repeated = service.create_pull_request(request)

    assert report.pull_request_id == 101
    assert report.number == 12
    assert report.diff_sha256 == change.diff_sha256
    assert report.test_run_id == test_report.test_run_id
    assert client.tree_entries[0]["path"] == "src/App.jsx"
    assert report == repeated
    assert client.pull_requests_created == 1


def test_pull_request_rejects_failed_tests(phase3_context):
    context = phase3_context
    plan, _, _, request = _approved_publication_context(context)
    store = FixArtifactStore(context["config"].workspace_dir)
    report_path = store.latest_report_path("tests", request.bug_id)
    payload = store.read_json(report_path)
    payload["overall_status"] = "failed"
    store.write_json("tests", request.bug_id, report_path.name, payload)
    client = FakeGitHubClient(plan.source_commit)
    service = PullRequestService(
        context["config"], github_client_factory=lambda _config: client
    )

    with pytest.raises(PullRequestWorkflowError, match="passing tests"):
        service.create_pull_request(request)
    assert client.blobs_created == 0


def test_pull_request_rejects_diff_changed_after_approval(phase3_context):
    context = phase3_context
    plan, _, _, request = _approved_publication_context(context)
    target = context["worktree"] / "src/App.jsx"
    target.write_text(target.read_text() + "// unapproved\n", encoding="utf-8")
    client = FakeGitHubClient(plan.source_commit)
    service = PullRequestService(
        context["config"], github_client_factory=lambda _config: client
    )

    with pytest.raises(PullRequestWorkflowError):
        service.create_pull_request(request)
    assert client.blobs_created == 0


def test_pull_request_reports_ci_failure(phase3_context):
    context = phase3_context
    plan, _, _, request = _approved_publication_context(context)
    client = FakeGitHubClient(plan.source_commit, ci_conclusion="failure")
    service = PullRequestService(
        context["config"], github_client_factory=lambda _config: client
    )

    report = service.create_pull_request(request)
    ci = service.refresh_ci(request.bug_id, request.plan_id)

    assert report.ci_status["check_runs"]["check_runs"][0]["conclusion"] == "failure"
    assert ci.state == "failure"


def test_pull_request_surfaces_provider_timeout_and_permission_failure(
    phase3_context,
):
    context = phase3_context
    plan, _, _, request = _approved_publication_context(context)
    timeout_client = FakeGitHubClient(plan.source_commit, failure="timeout")
    timeout_service = PullRequestService(
        context["config"],
        github_client_factory=lambda _config: timeout_client,
    )
    with pytest.raises(GitHubAPIError, match="timed out"):
        timeout_service.create_pull_request(request)

    permission_client = FakeGitHubClient(plan.source_commit, failure="permission")
    permission_service = PullRequestService(
        context["config"],
        github_client_factory=lambda _config: permission_client,
    )
    with pytest.raises(GitHubPermissionError):
        permission_service.create_pull_request(request)
    assert permission_client.blobs_created == 0


def test_modification_is_blocked_until_business_rule_and_approval(phase3_context):
    context = phase3_context
    llm = ModificationLLM()
    agent = CodeModificationAgent(
        context["config"], llm, context["worktrees"]
    )

    with pytest.raises(CodeModificationBlockedError, match="business rule"):
        agent.modify(
            "insurance-premium",
            context["initial_plan"].plan_id,
            context["worktree"],
        )

    assert llm.calls == 0
    assert (context["worktree"] / "src/App.jsx").read_text() == SOURCE


def test_modification_rejects_unapproved_plan(phase3_context):
    context = phase3_context
    initial = context["initial_plan"]
    plan = FixPlanWorkflowService(
        context["config"], context["worktrees"]
    ).provide_business_rule(
        "insurance-premium",
        initial.plan_id,
        BusinessRuleInputRequest(
            rule="TEST ONLY: premium equals 10% of amount.",
            reviewer="phase3-test-reviewer",
            test_only=True,
        ),
    )
    agent = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    )

    with pytest.raises(CodeModificationBlockedError, match="not been approved"):
        agent.modify("insurance-premium", plan.plan_id, context["worktree"])


def test_modification_applies_only_approved_exact_edit(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)
    agent = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    )

    change = agent.modify("insurance-premium", plan.plan_id, context["worktree"])

    updated = (context["worktree"] / "src/App.jsx").read_text(encoding="utf-8")
    assert change.status == "applied"
    assert change.plan_version == 2
    assert change.diff_sha256 == hashlib.sha256(
        context["worktrees"].git.get_diff(context["worktree"]).encode()
    ).hexdigest()
    assert "setPremium((Number(amount) + 100) * 0.1);" in updated
    assert _git(context["repository"], "status", "--porcelain") == ""
    assert _git(context["worktree"], "status", "--short") == "M src/App.jsx"


def test_modification_rejects_out_of_scope_patch_without_writing(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)
    agent = CodeModificationAgent(
        context["config"],
        ModificationLLM(path="../outside.jsx"),
        context["worktrees"],
    )

    with pytest.raises(CodeModificationBlockedError, match="outside"):
        agent.modify("insurance-premium", plan.plan_id, context["worktree"])

    assert (context["worktree"] / "src/App.jsx").read_text() == SOURCE


def test_modification_rejects_stale_patch_context(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)
    agent = CodeModificationAgent(
        context["config"],
        ModificationLLM(before_text="not in source"),
        context["worktrees"],
    )

    with pytest.raises(CodeModificationError, match="missing or not unique"):
        agent.modify("insurance-premium", plan.plan_id, context["worktree"])

    assert (context["worktree"] / "src/App.jsx").read_text() == SOURCE


def test_modification_rolls_back_after_partial_write(phase3_context, monkeypatch):
    context = phase3_context
    plan = _reviewed_plan(context)
    agent = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    )

    def fail_after_write(worktree, replacements):
        target = worktree / "src/App.jsx"
        target.write_text(replacements["src/App.jsx"], encoding="utf-8")
        raise OSError("simulated write failure")

    monkeypatch.setattr(agent, "_write_replacements", fail_after_write)
    with pytest.raises(CodeModificationError, match="restored"):
        agent.modify("insurance-premium", plan.plan_id, context["worktree"])

    assert (context["worktree"] / "src/App.jsx").read_text() == SOURCE
    assert _git(context["worktree"], "status", "--porcelain") == ""


def test_modification_accepts_absolute_worktree_edit_path(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)
    target = context["worktree"] / "src/App.jsx"
    agent = CodeModificationAgent(
        context["config"],
        ModificationLLM(path=str(target)),
        context["worktrees"],
    )

    change = agent.modify("insurance-premium", plan.plan_id, context["worktree"])

    assert change.changed_files[0].file_path == "src/App.jsx"
    assert "setPremium((Number(amount) + 100) * 0.1);" in target.read_text()


def test_modification_rejects_noop_patch(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)
    same = "    setAmount(Number(amount) + 100);"
    agent = CodeModificationAgent(
        context["config"],
        ModificationLLM(before_text=same, after_text=same),
        context["worktrees"],
    )

    with pytest.raises(CodeModificationError, match="does not change"):
        agent.modify("insurance-premium", plan.plan_id, context["worktree"])

    assert (context["worktree"] / "src/App.jsx").read_text() == SOURCE


def test_modification_rejects_missing_target_file(phase3_context):
    context = phase3_context
    agent = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    )

    with pytest.raises(CodeModificationBlockedError):
        agent._read_approved_file(context["worktree"], "src/Missing.jsx")


def test_modification_rejects_incorrect_worktree_path(phase3_context, tmp_path):
    context = phase3_context
    plan = _reviewed_plan(context)
    llm = ModificationLLM()
    agent = CodeModificationAgent(context["config"], llm, context["worktrees"])

    for wrong in (tmp_path / "nowhere", context["repository"]):
        with pytest.raises(CodeModificationBlockedError):
            agent.modify("insurance-premium", plan.plan_id, wrong)

    assert llm.calls == 0
    assert (context["worktree"] / "src/App.jsx").read_text() == SOURCE
    assert (context["repository"] / "src/App.jsx").read_text() == SOURCE


def test_modification_restores_file_when_atomic_replace_fails(
    phase3_context, monkeypatch
):
    context = phase3_context
    plan = _reviewed_plan(context)
    agent = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    )

    real_replace = os.replace

    def fail_replace(src, dst, *args, **kwargs):
        if Path(dst).is_relative_to(context["worktree"]):
            raise OSError("simulated disk failure")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr("app.agents.code_modification_agent.os.replace", fail_replace)
    with pytest.raises(CodeModificationError, match="restored"):
        agent.modify("insurance-premium", plan.plan_id, context["worktree"])

    assert (context["worktree"] / "src/App.jsx").read_text() == SOURCE
    assert _git(context["worktree"], "status", "--porcelain") == ""


def test_modification_fails_when_post_write_content_is_wrong(
    phase3_context, monkeypatch
):
    context = phase3_context
    plan = _reviewed_plan(context)
    agent = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    )

    def write_wrong_content(worktree, replacements):
        (worktree / "src/App.jsx").write_text(SOURCE + "// drift\n")

    monkeypatch.setattr(agent, "_write_replacements", write_wrong_content)
    with pytest.raises(CodeModificationError, match="Post-write verification"):
        agent.modify("insurance-premium", plan.plan_id, context["worktree"])

    assert (context["worktree"] / "src/App.jsx").read_text() == SOURCE


def test_modification_fails_when_write_is_silently_skipped(
    phase3_context, monkeypatch
):
    context = phase3_context
    plan = _reviewed_plan(context)
    agent = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    )
    monkeypatch.setattr(agent, "_write_replacements", lambda *_args: None)

    with pytest.raises(CodeModificationError, match="Post-write verification"):
        agent.modify("insurance-premium", plan.plan_id, context["worktree"])

    assert (context["worktree"] / "src/App.jsx").read_text() == SOURCE


def test_modified_plan_invalidates_its_plan_approval(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)
    store = FixArtifactStore(context["config"].workspace_dir)
    plan_path = store.plan_path("insurance-premium", plan.plan_id)
    payload = store.read_json(plan_path)
    payload["acceptance_criteria"].append("Tampered after approval.")
    store.write_json("fix-plans", "insurance-premium", plan_path.name, payload)

    with pytest.raises(CodeModificationBlockedError, match="not been approved"):
        CodeModificationAgent(
            context["config"], ModificationLLM(), context["worktrees"]
        ).modify("insurance-premium", plan.plan_id, context["worktree"])


def test_required_integration_tests_not_configured_block_final_approval(
    phase3_context,
):
    context = phase3_context
    initial = context["initial_plan"].model_copy(update={
        "test_requirements": [
            RegressionRequirement(
                scenario="Run integration regression.",
                test_type="integration",
                expected_result="The approved premium displays.",
                evidence_ids=["ev-submit"],
            )
        ]
    })
    context["initial_plan"] = initial
    store = FixArtifactStore(context["config"].workspace_dir)
    store.write_json(
        "fix-plans",
        "insurance-premium",
        "plan-v001.json",
        initial.model_dump(mode="json"),
    )
    plan = _reviewed_plan(context)
    change = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    ).modify("insurance-premium", plan.plan_id, context["worktree"])
    report = Phase3TestingAgent(
        context["config"], context["worktrees"]
    ).run("insurance-premium", plan.plan_id, context["worktree"])

    assert report.unit_test_status == "passed"
    assert report.integration_test_status == "not_run"
    assert report.overall_status == "not_run"
    with pytest.raises(ApprovalError, match="all required tests"):
        ApprovalAgent(
            context["config"], context["worktrees"]
        ).record_decision(
            ApprovalDecisionRequest(
                bug_id="insurance-premium",
                plan_id=plan.plan_id,
                plan_version=plan.plan_version,
                stage="final",
                decision="approved",
                reviewer="blocked-reviewer",
                diff_sha256=change.diff_sha256,
            )
        )


def test_test_runner_timeout_is_distinct_and_bounded(phase3_context):
    context = phase3_context
    config = Settings(
        _env_file=None,
        workspace_dir=context["config"].workspace_dir,
        worktree_root=context["config"].worktree_root,
        test_timeout_seconds=1,
        max_test_output_chars=1024,
    )
    execution = Phase3TestingAgent(
        config, context["worktrees"]
    )._execute(
        "unit",
        [sys.executable, "-c", "import time; time.sleep(5)"],
        context["worktree"],
    )

    assert execution.status == "timed_out"
    assert "exceeded 1 seconds" in execution.reason
    assert execution.duration_seconds < 5


def test_test_runner_captures_nonzero_exit_code(phase3_context):
    context = phase3_context
    execution = Phase3TestingAgent(
        context["config"], context["worktrees"]
    )._execute(
        "unit",
        [sys.executable, "-c", "raise SystemExit(7)"],
        context["worktree"],
    )

    assert execution.status == "failed"
    assert execution.exit_code == 7


def test_test_runner_start_error_is_distinct(phase3_context, monkeypatch):
    context = phase3_context

    def fail_to_start(*args, **kwargs):
        raise PermissionError("execution denied")

    monkeypatch.setattr(
        "app.agents.testing_agent.subprocess.Popen", fail_to_start
    )
    execution = Phase3TestingAgent(
        context["config"], context["worktrees"]
    )._execute("unit", [sys.executable], context["worktree"])

    assert execution.status == "error"
    assert Phase3TestingAgent._overall_status(
        [execution], {"unit"}, ["unit"], False
    ) == "error"


def test_test_runner_limits_output_and_uses_worktree_cwd(phase3_context):
    context = phase3_context
    config = Settings(
        _env_file=None,
        workspace_dir=context["config"].workspace_dir,
        worktree_root=context["config"].worktree_root,
        max_test_output_chars=1024,
    )
    execution = Phase3TestingAgent(
        config, context["worktrees"]
    )._execute(
        "unit",
        [
            sys.executable,
            "-c",
            "import os; print(os.getcwd()); print('x' * 5000)",
        ],
        context["worktree"],
    )

    assert execution.status == "passed"
    assert Path(execution.output_excerpt.splitlines()[0]).resolve() == (
        context["worktree"].resolve()
    )
    assert execution.output_excerpt.endswith("[output truncated]")


def test_test_runner_without_required_test_command_is_not_a_pass(phase3_context):
    execution = Phase3TestExecution(
        category="unit",
        command=[],
        status="not_run",
        duration_seconds=0,
    )

    assert Phase3TestingAgent._overall_status(
        [execution], {"unit"}, ["unit"], False
    ) == "not_run"
    assert Phase3TestingAgent._overall_status(
        [execution], set(), [], False
    ) == "not_run"


def test_tests_and_final_approval_are_bound_to_the_current_diff(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)
    change = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    ).modify("insurance-premium", plan.plan_id, context["worktree"])
    report = Phase3TestingAgent(
        context["config"], context["worktrees"]
    ).run("insurance-premium", plan.plan_id, context["worktree"])

    assert report.unit_test_status == "passed"
    assert report.overall_status == "passed"
    assert report.diff_sha256 == change.diff_sha256
    assert report.test_only is True
    approval = ApprovalAgent(
        context["config"], context["worktrees"]
    ).record_decision(
        ApprovalDecisionRequest(
            bug_id="insurance-premium",
            plan_id=plan.plan_id,
            plan_version=plan.plan_version,
            stage="final",
            decision="approved",
            reviewer="phase3-final-reviewer",
            diff_sha256=change.diff_sha256,
        )
    )
    assert approval.decision == "approved"
    assert approval.test_run_id == report.test_run_id
    assert approval.diff_sha256 == change.diff_sha256
    assert approval.test_only is True

    with pytest.raises(ApprovalError, match="different decision"):
        ApprovalAgent(
            context["config"], context["worktrees"]
        ).record_decision(
            ApprovalDecisionRequest(
                bug_id="insurance-premium",
                plan_id=plan.plan_id,
                plan_version=plan.plan_version,
                stage="final",
                decision="rejected",
                reviewer="second-final-reviewer",
                diff_sha256=change.diff_sha256,
            )
        )

    changed = context["worktree"] / "src/App.jsx"
    changed.write_text(
        changed.read_text(encoding="utf-8") + "\n// post-approval change\n",
        encoding="utf-8",
    )
    latest = ApprovalAgent(
        context["config"], context["worktrees"]
    ).latest_final_approval("insurance-premium")
    assert latest is not None
    assert latest.valid is False


def test_final_approval_rejects_missing_tests(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)
    change = CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    ).modify("insurance-premium", plan.plan_id, context["worktree"])
    approval = ApprovalAgent(
        context["config"], context["worktrees"]
    )

    with pytest.raises(ApprovalError, match="test report"):
        approval.record_decision(
            ApprovalDecisionRequest(
                bug_id="insurance-premium",
                plan_id=plan.plan_id,
                plan_version=plan.plan_version,
                stage="final",
                decision="approved",
                reviewer="phase3-final-reviewer",
                diff_sha256=change.diff_sha256,
            )
        )


def test_testing_requires_code_change(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)

    with pytest.raises(
        Phase3TestRunnerError, match="No code change report"
    ):
        Phase3TestingAgent(context["config"], context["worktrees"]).run(
            "insurance-premium", plan.plan_id, context["worktree"]
        )


def test_plan_approval_duplicate_is_rejected(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)
    request = ApprovalDecisionRequest(
        bug_id="insurance-premium",
        plan_id=plan.plan_id,
        plan_version=plan.plan_version,
        stage="plan",
        decision="approved",
        reviewer="duplicate-reviewer",
    )
    approvals = ApprovalAgent(context["config"], context["worktrees"])
    approvals.record_decision(request)

    with pytest.raises(ApprovalError, match="Duplicate"):
        approvals.record_decision(request)


def test_conflicting_plan_decision_is_rejected(phase3_context):
    context = phase3_context
    plan = _reviewed_plan(context)
    approvals = ApprovalAgent(context["config"], context["worktrees"])

    with pytest.raises(ApprovalError, match="different decision"):
        approvals.record_decision(
            ApprovalDecisionRequest(
                bug_id="insurance-premium",
                plan_id=plan.plan_id,
                plan_version=plan.plan_version,
                stage="plan",
                decision="rejected",
                reviewer="second-reviewer",
            )
        )


def test_phase3_api_completes_human_gated_workflow(phase3_context, monkeypatch):
    context = phase3_context
    monkeypatch.setattr(phase3_routes.settings, "workflow_approval_token", SecretStr("test-operator-token"))
    monkeypatch.setattr(phase3_routes.settings, "workflow_reviewer_id", "api-reviewer")
    initial = context["initial_plan"]
    config = context["config"]
    worktrees = context["worktrees"]
    app.dependency_overrides.update({
        fix_plan_routes.get_fix_plan_workflow_service:
            lambda: FixPlanWorkflowService(config, worktrees),
        phase3_routes.get_approval_agent:
            lambda: ApprovalAgent(config, worktrees),
        phase3_routes.get_code_modification_agent:
            lambda: CodeModificationAgent(
                config, ModificationLLM(), worktrees
            ),
        phase3_routes.get_testing_agent:
            lambda: Phase3TestingAgent(config, worktrees),
        phase3_routes.get_workflow_service:
            lambda: Phase3WorkflowService(config),
    })
    try:
        with TestClient(app) as client:
            revised = client.post(
                f"/api/fixes/plans/insurance-premium/{initial.plan_id}/business-rule",
                json={
                    "rule": "TEST ONLY: premium equals 10% of amount.",
                    "reviewer": "api-reviewer",
                    "test_only": True,
                },
            )
            assert revised.status_code == 200, revised.text
            plan = revised.json()

            approved = client.post(
                "/api/fixes/approvals",
                headers={"Authorization": "Bearer test-operator-token"},
                json={
                    "bug_id": "insurance-premium",
                    "plan_id": plan["plan_id"],
                    "plan_version": plan["plan_version"],
                    "stage": "plan",
                    "decision": "approved",
                    "reviewer": "api-reviewer",
                },
            )
            assert approved.status_code == 200, approved.text

            changed = client.post(
                "/api/fixes/code-modifications",
                json={
                    "bug_id": "insurance-premium",
                    "plan_id": plan["plan_id"],
                    "worktree_path": str(context["worktree"]),
                },
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["diff"]

            tested = client.post(
                "/api/fixes/tests/run",
                json={
                    "bug_id": "insurance-premium",
                    "plan_id": plan["plan_id"],
                    "worktree_path": str(context["worktree"]),
                },
            )
            assert tested.status_code == 200, tested.text
            assert tested.json()["overall_status"] == "passed"

            final = client.post(
                "/api/fixes/approvals",
                headers={"Authorization": "Bearer test-operator-token"},
                json={
                    "bug_id": "insurance-premium",
                    "plan_id": plan["plan_id"],
                    "plan_version": plan["plan_version"],
                    "stage": "final",
                    "decision": "approved",
                    "reviewer": "api-reviewer",
                    "diff_sha256": changed.json()["diff_sha256"],
                },
            )
            assert final.status_code == 200, final.text
            assert final.json()["valid"] is True

            code_report = client.get(
                "/api/fixes/insurance-premium/code-modifications/latest"
            )
            test_report = client.get("/api/fixes/insurance-premium/tests/latest")
            history = client.get(
                f"/api/fixes/approvals/insurance-premium/{plan['plan_id']}/history"
            )
            latest_approval = client.get(
                "/api/fixes/insurance-premium/approvals/latest"
            )
            assert code_report.status_code == 200
            assert test_report.status_code == 200
            assert code_report.json()["test_only"] is True
            assert test_report.json()["test_only"] is True
            assert final.json()["test_only"] is True
            assert history.status_code == 200
            assert len(history.json()) == 2
            assert latest_approval.status_code == 200

            status = client.get("/api/fixes/insurance-premium/workflow")
            assert status.status_code == 200
            assert status.json()["status"] == "test_only_completed"
            assert status.json()["test_only"] is True
    finally:
        for dependency in (
            fix_plan_routes.get_fix_plan_workflow_service,
            phase3_routes.get_approval_agent,
            phase3_routes.get_code_modification_agent,
            phase3_routes.get_testing_agent,
            phase3_routes.get_workflow_service,
        ):
            app.dependency_overrides.pop(dependency, None)


def test_testing_agent_links_repository_node_modules_during_run(
    phase3_context, monkeypatch
):
    context = phase3_context
    repo_node_modules = context["repository"] / "node_modules" / ".bin"
    repo_node_modules.mkdir(parents=True)
    (repo_node_modules / "tool").write_text("ok", encoding="utf-8")
    (context["repository"] / ".gitignore").write_text(
        "node_modules\n", encoding="utf-8"
    )
    _git(context["repository"], "add", ".gitignore")
    _git(context["repository"], "commit", "-m", "ignore node_modules")
    # Re-create worktree from the commit that includes .gitignore? Actually
    # TestingAgent removes the symlink before checking git status, so even
    # without .gitignore in worktree it stays clean.
    plan = _reviewed_plan(context)
    CodeModificationAgent(
        context["config"], ModificationLLM(), context["worktrees"]
    ).modify("insurance-premium", plan.plan_id, context["worktree"])

    agent = Phase3TestingAgent(context["config"], context["worktrees"])
    saw_symlink = []

    def fake_detect(_worktree, _plan):
        return {"unit": ["echo", "ok"]}, {"unit"}, {}

    def fake_execute(category, command, worktree):
        saw_symlink.append((worktree / "node_modules").is_symlink())
        return Phase3TestExecution(
            category=category,
            command=command,
            status="passed",
            exit_code=0,
            duration_seconds=0.01,
        )

    monkeypatch.setattr(agent, "_detect_commands", fake_detect)
    monkeypatch.setattr(agent, "_execute", fake_execute)

    report = agent.run("insurance-premium", plan.plan_id, context["worktree"])
    assert saw_symlink == [True]
    assert not (context["worktree"] / "node_modules").exists()
    assert report.overall_status == "passed"
