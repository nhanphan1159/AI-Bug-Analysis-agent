import base64
import json
import os

import httpx
import pytest

from app.integrations.github import (
    GitHubAPIError,
    GitHubClient,
    GitHubPermissionError,
    GitHubRepositoryNotAllowedError,
)


def _client(handler, *, allowlist="octo/example", sleeps=None):
    return GitHubClient(
        "https://api.github.test",
        "test-token",
        allowlist,
        transport=httpx.MockTransport(handler),
        sleep=(sleeps if sleeps is not None else []).append,
    )


def test_github_client_reads_repository_branches_commits_diff_pr_and_ci():
    def handler(request):
        assert request.headers["Authorization"] == "Bearer test-token"
        assert request.headers["Accept"] == "application/vnd.github+json" or (
            request.headers["Accept"] == "application/vnd.github.diff"
        )
        if request.url.path == "/repos/octo/example":
            return httpx.Response(200, json={
                "full_name": "octo/example",
                "default_branch": "main",
                "permissions": {"push": True},
            })
        if request.url.path.endswith("/branches"):
            return httpx.Response(200, json=[{"name": "main", "protected": True}])
        if request.url.path.endswith("/commits"):
            return httpx.Response(200, json=[{"sha": "abc123"}])
        if "/compare/main...fix%2Fbug" in str(request.url):
            if request.headers["Accept"] == "application/vnd.github.diff":
                return httpx.Response(200, text="diff --git a/a b/a\n")
            return httpx.Response(200, json={"status": "ahead", "files": []})
        if request.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[{"number": 2, "head": {"ref": "fix/bug"}}])
        if request.url.path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": [{"conclusion": "success"}]})
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"state": "success"})
        raise AssertionError(f"Unexpected request: {request.url}")

    with _client(handler) as client:
        repository = client.get_repository("octo/example")
        branches = client.list_branches("octo/example")
        commits = client.list_commits("octo/example")
        comparison = client.compare_commits("octo/example", "main", "fix/bug")
        diff = client.get_diff("octo/example", "main", "fix/bug")
        pulls = client.list_pull_requests("octo/example", head="octo:fix/bug")
        ci = client.get_ci_status("octo/example", "abc123")

    assert repository["default_branch"] == "main"
    assert branches[0]["protected"] is True
    assert commits[0]["sha"] == "abc123"
    assert comparison["status"] == "ahead"
    assert diff.startswith("diff --git")
    assert pulls[0]["number"] == 2
    assert ci["check_runs"]["check_runs"][0]["conclusion"] == "success"
    assert ci["commit_status"]["state"] == "success"


def test_github_client_rejects_repositories_outside_allowlist():
    def handler(_request):
        raise AssertionError("Disallowed repositories must not make requests")

    with _client(handler) as client:
        with pytest.raises(GitHubRepositoryNotAllowedError):
            client.get_repository("someone/else")


def test_github_client_retries_rate_limited_read():
    calls = 0
    sleeps = []

    def handler(_request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                403,
                headers={"X-RateLimit-Remaining": "0", "Retry-After": "3"},
            )
        return httpx.Response(200, json={"full_name": "octo/example"})

    with _client(handler, sleeps=sleeps) as client:
        assert client.get_repository("octo/example")["full_name"] == "octo/example"
    assert calls == 2
    assert sleeps == [3.0]


def test_github_client_reuses_existing_pull_request():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/repos/octo/example":
            return httpx.Response(200, json={
                "permissions": {"push": True},
            })
        if request.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[
                {"number": 12, "head": {"ref": "fix/bug"}, "base": {"ref": "main"}}
            ])
        raise AssertionError(f"Unexpected request: {request.url}")

    with _client(handler) as client:
        result = client.create_pull_request(
            "octo/example",
            title="Fix bug",
            body="Approved change.",
            head="fix/bug",
            base="main",
        )
    assert result["number"] == 12
    assert all(method != "POST" for method, _ in calls)


def test_github_client_creates_or_reuses_only_the_matching_branch_ref():
    created = False
    methods = []
    branch_sha = "a" * 40

    def handler(request):
        nonlocal created
        methods.append(request.method)
        if request.url.path.endswith("/branches/fix/bug"):
            if not created:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(
                200, json={"name": "fix/bug", "commit": {"sha": branch_sha}}
            )
        if request.url.path.endswith("/git/refs"):
            assert request.method == "POST"
            payload = json.loads(request.content)
            assert payload == {
                "ref": "refs/heads/fix/bug",
                "sha": branch_sha,
            }
            created = True
            return httpx.Response(
                201,
                json={
                    "ref": "refs/heads/fix/bug",
                    "object": {"sha": branch_sha},
                },
            )
        raise AssertionError(f"Unexpected request: {request.url}")

    with _client(handler) as client:
        first = client._create_branch_ref(
            "octo/example", "fix/bug", branch_sha
        )
        second = client._create_branch_ref(
            "octo/example", "fix/bug", branch_sha
        )

    assert first["object"]["sha"] == branch_sha
    assert second["commit"]["sha"] == branch_sha
    assert methods == ["GET", "POST", "GET"]


def test_github_client_rejects_reusing_branch_ref_at_another_commit():
    def handler(request):
        assert request.method == "GET"
        return httpx.Response(
            200, json={"commit": {"sha": "b" * 40}}
        )

    with _client(handler) as client:
        with pytest.raises(GitHubAPIError, match="another commit"):
            client._create_branch_ref("octo/example", "fix/bug", "a" * 40)


def test_github_client_uses_git_data_api_for_approved_commit_objects():
    calls = []

    def handler(request):
        payload = request.read()
        calls.append((request.url.path, payload))
        if request.url.path.endswith("/git/blobs"):
            body = json.loads(payload)
            assert body["encoding"] == "base64"
            assert body["content"] == base64.b64encode(b"approved").decode()
            return httpx.Response(201, json={"sha": "a" * 40})
        if request.url.path.endswith("/git/trees"):
            body = json.loads(payload)
            assert body["base_tree"] == "b" * 40
            assert body["tree"] == [{
                "path": "src/App.jsx",
                "mode": "100644",
                "type": "blob",
                "sha": "a" * 40,
            }]
            return httpx.Response(201, json={"sha": "c" * 40})
        if request.url.path.endswith("/git/commits"):
            body = json.loads(payload)
            assert body["parents"] == ["b" * 40]
            assert body["tree"] == "c" * 40
            assert body["author"] == body["committer"]
            return httpx.Response(
                201,
                json={"sha": "d" * 40, "parents": [{"sha": "b" * 40}]},
            )
        raise AssertionError(f"Unexpected request: {request.url}")

    with _client(handler) as client:
        blob = client._create_blob("octo/example", b"approved")
        tree = client._create_tree(
            "octo/example",
            "b" * 40,
            [{
                "path": "src/App.jsx",
                "mode": "100644",
                "type": "blob",
                "sha": blob["sha"],
            }],
        )
        commit = client._create_commit(
            "octo/example",
            message="approved",
            tree=tree["sha"],
            parent="b" * 40,
            author={"name": "Agent", "email": "agent@example.invalid", "date": "2025-01-01T00:00:00Z"},
            committer={"name": "Agent", "email": "agent@example.invalid", "date": "2025-01-01T00:00:00Z"},
        )

    assert commit["sha"] == "d" * 40
    assert len(calls) == 3


def test_github_client_rejects_pr_creation_without_write_permission():
    def handler(request):
        assert request.url.path == "/repos/octo/example"
        return httpx.Response(200, json={"permissions": {"push": False}})

    with _client(handler) as client:
        with pytest.raises(GitHubPermissionError):
            client.create_pull_request(
                "octo/example",
                title="Fix bug",
                body="Approved change.",
                head="fix/bug",
                base="main",
            )


@pytest.mark.provider
def test_github_provider_credentials_can_read_configured_test_repository():
    token = os.environ.get("GITHUB_TEST_TOKEN")
    repository = os.environ.get("GITHUB_TEST_REPOSITORY")
    if not (token and repository):
        pytest.skip(
            "Set GITHUB_TEST_TOKEN and GITHUB_TEST_REPOSITORY to run provider-backed GitHub tests"
        )
    with GitHubClient(
        "https://api.github.com",
        token,
        repository,
    ) as client:
        metadata = client.get_repository(repository)
    assert metadata.get("full_name", "").casefold() == repository.casefold()
