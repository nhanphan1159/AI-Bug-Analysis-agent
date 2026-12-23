"""Regression tests for publication retries after remote side effects."""

import pytest

from app.integrations.github import GitHubAPIError
from app.services.fix_artifact_store import FixArtifactStore
from app.services.pull_request_workflow import PullRequestService, PullRequestWorkflowError
from test_phase3 import FakeGitHubClient, _approved_publication_context, phase3_context


class RetryGitHubClient(FakeGitHubClient):
    def __init__(self, base_sha):
        super().__init__(base_sha)
        self.remote_sha = None
        self.remote_tree = None
        self.remote_pr = None
        self.branch_creates = 0
        self.pr_creates = 0
        self.fail_ci_once = True
        self.return_existing_branch = False

    def _create_branch_ref(self, repository, branch, sha):
        self.branch_creates += 1
        if self.remote_sha is not None:
            if self.return_existing_branch:
                return {"commit": {"sha": self.remote_sha}}
            raise GitHubAPIError("A GitHub branch with this name already points to another commit")
        self.remote_sha = sha
        self.remote_tree = "e" * 40
        return {}

    def get_branch(self, repository, branch):
        if branch == "main":
            return super().get_branch(repository, branch)
        return {"commit": {"sha": self.remote_sha}}

    def get_commit(self, repository, sha):
        if sha == self.base_sha:
            return super().get_commit(repository, sha)
        return {
            "sha": sha,
            "parents": [{"sha": self.base_sha}],
            "commit": {"tree": {"sha": self.remote_tree}},
        }

    def create_pull_request(self, repository, **kwargs):
        self.pr_creates += 1
        pr = super().create_pull_request(repository, **kwargs)
        self.remote_pr = {
            **pr,
            "title": kwargs["title"],
            "body": kwargs["body"],
            "state": "open",
            "head": {"ref": kwargs["head"], "sha": self.remote_sha, "repo": {"full_name": repository}},
            "base": {"ref": kwargs["base"], "sha": self.base_sha, "repo": {"full_name": repository}},
        }
        return self.remote_pr

    def list_pull_requests(self, repository, **kwargs):
        assert kwargs["state"] == "all"
        assert kwargs["head"] == "acme:fix/insurance-premium"
        assert kwargs["base"] == "main"
        return [self.remote_pr] if self.remote_pr else []

    def get_ci_status(self, repository, sha):
        if self.fail_ci_once:
            self.fail_ci_once = False
            raise GitHubAPIError("CI read failed")
        return super().get_ci_status(repository, sha)


def _setup(phase3_context):
    context = phase3_context
    plan, change, _tests, request = _approved_publication_context(context)
    client = RetryGitHubClient(plan.source_commit)
    service = PullRequestService(context["config"], github_client_factory=lambda _: client)
    store = FixArtifactStore(context["config"].workspace_dir)
    path = store.artifact_path("pull-requests", request.bug_id, f"pr-{plan.plan_id}-v{plan.plan_version}.json")
    with pytest.raises(GitHubAPIError, match="CI read failed"):
        service.create_pull_request(request)
    assert not path.exists()
    assert client.branch_creates == 1
    assert client.pr_creates == 1
    return service, client, request, path, change


def test_retry_recovers_remote_pr_after_ci_read_failure(phase3_context):
    service, client, request, path, change = _setup(phase3_context)

    report = service.create_pull_request(request)

    assert report.commit_sha == client.remote_sha
    assert report.diff_sha256 == change.diff_sha256
    assert report.number == client.remote_pr["number"]
    assert report.ci_status["check_runs"]["check_runs"][0]["conclusion"] == "success"
    assert client.pr_creates == 1
    assert service.artifacts.read_json(path)["commit_sha"] == client.remote_sha
    assert service.create_pull_request(request) == report


def test_retry_rejects_unverified_remote_branch(phase3_context):
    service, client, request, path, _ = _setup(phase3_context)
    client.remote_tree = "a" * 40

    with pytest.raises(PullRequestWorkflowError, match="remote branch"):
        service.create_pull_request(request)

    assert client.pr_creates == 1
    assert not path.exists()


def test_retry_rejects_existing_same_sha_branch_with_tampered_pr(phase3_context):
    service, client, request, path, _ = _setup(phase3_context)
    client.remote_pr["body"] = "Unrelated change"
    client.return_existing_branch = True

    with pytest.raises(PullRequestWorkflowError, match="remote pull request"):
        service.create_pull_request(request)

    assert not path.exists()
    assert client.pr_creates == 1


def test_retry_rejects_closed_remote_pr(phase3_context):
    service, client, request, path, _ = _setup(phase3_context)
    assert client.remote_pr is not None
    client.remote_pr["state"] = "closed"

    with pytest.raises(PullRequestWorkflowError, match="remote pull request"):
        service.create_pull_request(request)

    assert client.pr_creates == 1
    assert not path.exists()


def test_retry_rejects_unverified_remote_pr(phase3_context):
    service, client, request, path, _ = _setup(phase3_context)
    client.remote_pr["body"] = "Unrelated change"

    with pytest.raises(PullRequestWorkflowError, match="remote pull request"):
        service.create_pull_request(request)

    assert client.pr_creates == 1
    assert not path.exists()
