import base64
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Literal
from urllib.parse import quote, urlsplit

import httpx

from app.config import Settings


logger = logging.getLogger(__name__)
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_API_VERSION = "2026-03-10"


class GitHubError(RuntimeError):
    """Base error for GitHub integration failures."""


class GitHubConfigurationError(GitHubError):
    """GitHub authentication or endpoint configuration is invalid."""


class GitHubAPIError(GitHubError):
    """A GitHub REST API request failed."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class GitHubPermissionError(GitHubError):
    """The configured token lacks required repository permissions."""


class GitHubRepositoryNotAllowedError(GitHubError):
    """The repository is not in the configured allowlist."""


def _validate_api_url(api_url: str) -> str:
    parsed = urlsplit(api_url.strip())
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or (
            parsed.scheme != "https"
            and parsed.hostname not in {"localhost", "127.0.0.1"}
        )
    ):
        raise GitHubConfigurationError(
            "GitHub API URL must be HTTPS without credentials or query parameters"
        )
    return api_url.rstrip("/")


class GitHubClient:
    """Allowlist-enforced client for GitHub's official REST API."""

    def __init__(
        self,
        api_url: str,
        token: str,
        allowed_repositories: str | list[str],
        *,
        timeout_seconds: int = 15,
        max_retries: int = 3,
        api_version: str = _API_VERSION,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.api_url = _validate_api_url(api_url)
        if not token:
            raise GitHubConfigurationError("GitHub token is not configured")
        raw_allowed = (
            allowed_repositories.split(",")
            if isinstance(allowed_repositories, str)
            else allowed_repositories
        )
        self.allowed_repositories = {
            self._normalize_repository(repository)
            for repository in raw_allowed
            if repository.strip()
        }
        if not self.allowed_repositories:
            raise GitHubConfigurationError(
                "GITHUB_ALLOWED_REPOSITORIES must allow at least one repository"
            )
        self.max_retries = max_retries
        self._sleep = sleep
        self._client = httpx.Client(
            base_url=self.api_url,
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": api_version,
            },
        )

    @staticmethod
    def _normalize_repository(repository: str) -> str:
        normalized = repository.strip().strip("/")
        if not _REPOSITORY.fullmatch(normalized):
            raise GitHubConfigurationError(
                "GitHub repository names must use owner/repository format"
            )
        return normalized.casefold()

    def __enter__(self) -> "GitHubClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _repository_path(self, repository: str) -> str:
        normalized = self._normalize_repository(repository)
        if normalized not in self.allowed_repositories:
            raise GitHubRepositoryNotAllowedError(
                "GitHub repository is not in the configured allowlist"
            )
        owner, name = repository.strip("/").split("/", 1)
        return f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}"

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(60.0, max(0.0, float(retry_after)))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    return min(
                        60.0,
                        max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds()),
                    )
                except (TypeError, ValueError, OverflowError):
                    pass
        reset = response.headers.get("X-RateLimit-Reset")
        if reset:
            try:
                return min(
                    60.0,
                    max(0.0, float(reset) - datetime.now(timezone.utc).timestamp()),
                )
            except ValueError:
                pass
        return min(0.25 * (2**attempt), 5.0)

    @staticmethod
    def _is_rate_limited(response: httpx.Response) -> bool:
        return (
            response.status_code == 429
            or (
                response.status_code == 403
                and (
                    response.headers.get("X-RateLimit-Remaining") == "0"
                    or "Retry-After" in response.headers
                )
            )
        )

    def _request(
        self,
        method: Literal["GET", "POST"],
        path: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        accept: str | None = None,
        retry_safe: bool | None = None,
    ) -> httpx.Response:
        headers = {"Accept": accept} if accept else None
        can_retry = method == "GET" if retry_safe is None else retry_safe
        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.request(
                    method,
                    path,
                    params=params,
                    json=payload,
                    headers=headers,
                )
            except httpx.TimeoutException as exc:
                if attempt >= self.max_retries or not can_retry:
                    raise GitHubAPIError("GitHub API request timed out") from exc
                self._sleep(min(0.25 * (2**attempt), 5.0))
                continue
            except httpx.TransportError as exc:
                if attempt >= self.max_retries or not can_retry:
                    raise GitHubAPIError("GitHub API request failed") from exc
                self._sleep(min(0.25 * (2**attempt), 5.0))
                continue

            retryable = (
                response.status_code in _RETRYABLE_STATUS_CODES
                or self._is_rate_limited(response)
            )
            if retryable and attempt < self.max_retries and can_retry:
                self._sleep(self._retry_delay(response, attempt))
                continue
            if response.status_code == 403:
                raise GitHubPermissionError(
                    "GitHub denied the operation; verify token permissions"
                )
            if response.is_error:
                logger.warning(
                    "GitHub API returned HTTP %s", response.status_code
                )
                raise GitHubAPIError(
                    f"GitHub API request failed with HTTP {response.status_code}",
                    status_code=response.status_code,
                )
            return response
        raise GitHubAPIError("GitHub API request failed after retries")

    def _get_json(
        self, path: str, params: dict[str, Any] | None = None
    ) -> Any:
        try:
            return self._request("GET", path, params=params).json()
        except ValueError as exc:
            raise GitHubAPIError("GitHub API returned invalid JSON") from exc

    @staticmethod
    def _validate_pagination(per_page: int, page: int) -> None:
        if not 1 <= per_page <= 100 or page < 1:
            raise ValueError("Pagination requires per_page 1–100 and page >= 1")

    def get_repository(self, repository: str) -> dict[str, Any]:
        value = self._get_json(self._repository_path(repository))
        if not isinstance(value, dict):
            raise GitHubAPIError("GitHub repository response is invalid")
        return value

    def get_branch(self, repository: str, branch: str) -> dict[str, Any]:
        path = self._repository_path(repository)
        value = self._get_json(
            f"{path}/branches/{quote(branch, safe='/')}"
        )
        if not isinstance(value, dict):
            raise GitHubAPIError("GitHub branch response is invalid")
        return value

    def list_branches(
        self, repository: str, *, per_page: int = 100, page: int = 1
    ) -> list[dict[str, Any]]:
        self._validate_pagination(per_page, page)
        value = self._get_json(
            f"{self._repository_path(repository)}/branches",
            {"per_page": per_page, "page": page},
        )
        if not isinstance(value, list) or any(
            not isinstance(item, dict) for item in value
        ):
            raise GitHubAPIError("GitHub branches response is invalid")
        return value

    def list_commits(
        self,
        repository: str,
        *,
        sha: str | None = None,
        per_page: int = 100,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        self._validate_pagination(per_page, page)
        params: dict[str, Any] = {"per_page": per_page, "page": page}
        if sha:
            params["sha"] = sha
        value = self._get_json(
            f"{self._repository_path(repository)}/commits", params
        )
        if not isinstance(value, list) or any(
            not isinstance(item, dict) for item in value
        ):
            raise GitHubAPIError("GitHub commits response is invalid")
        return value

    def get_commit(self, repository: str, ref: str) -> dict[str, Any]:
        value = self._get_json(
            f"{self._repository_path(repository)}/commits/{quote(ref, safe='')}"
        )
        if not isinstance(value, dict):
            raise GitHubAPIError("GitHub commit response is invalid")
        return value

    def get_file_content(
        self, repository: str, path: str, *, ref: str
    ) -> dict[str, Any]:
        value = self._get_json(
            f"{self._repository_path(repository)}/contents/"
            f"{quote(path, safe='/')}",
            {"ref": ref},
        )
        if not isinstance(value, dict):
            raise GitHubAPIError("GitHub file-content response is invalid")
        return value

    def compare_commits(self, repository: str, base: str, head: str) -> dict[str, Any]:
        value = self._get_json(
            f"{self._repository_path(repository)}/compare/"
            f"{quote(base, safe='')}...{quote(head, safe='')}"
        )
        if not isinstance(value, dict):
            raise GitHubAPIError("GitHub comparison response is invalid")
        return value

    def get_diff(self, repository: str, base: str, head: str) -> str:
        response = self._request(
            "GET",
            f"{self._repository_path(repository)}/compare/"
            f"{quote(base, safe='')}...{quote(head, safe='')}",
            accept="application/vnd.github.diff",
        )
        return response.text

    def list_pull_requests(
        self,
        repository: str,
        *,
        state: Literal["open", "closed", "all"] = "open",
        head: str | None = None,
        base: str | None = None,
        per_page: int = 100,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        self._validate_pagination(per_page, page)
        params: dict[str, Any] = {
            "state": state,
            "per_page": per_page,
            "page": page,
        }
        if head:
            params["head"] = head
        if base:
            params["base"] = base
        value = self._get_json(
            f"{self._repository_path(repository)}/pulls", params
        )
        if not isinstance(value, list) or any(
            not isinstance(item, dict) for item in value
        ):
            raise GitHubAPIError("GitHub pull request response is invalid")
        return value

    def get_ci_status(self, repository: str, ref: str) -> dict[str, Any]:
        path = self._repository_path(repository)
        escaped_ref = quote(ref, safe="")
        check_runs = self._get_json(
            f"{path}/commits/{escaped_ref}/check-runs"
        )
        statuses = self._get_json(
            f"{path}/commits/{escaped_ref}/status"
        )
        if not isinstance(check_runs, dict) or not isinstance(statuses, dict):
            raise GitHubAPIError("GitHub CI status response is invalid")
        return {"check_runs": check_runs, "commit_status": statuses}

    def _post_json(
        self,
        repository: str,
        endpoint: str,
        payload: dict[str, Any],
        *,
        retry_safe: bool = False,
    ) -> dict[str, Any]:
        response = self._request(
            "POST",
            f"{self._repository_path(repository)}{endpoint}",
            payload=payload,
            retry_safe=retry_safe,
        )
        try:
            value = response.json()
        except ValueError as exc:
            raise GitHubAPIError("GitHub API returned invalid JSON") from exc
        if not isinstance(value, dict):
            raise GitHubAPIError("GitHub API response is invalid")
        return value

    def _create_blob(self, repository: str, content: bytes) -> dict[str, Any]:
        return self._post_json(
            repository,
            "/git/blobs",
            {
                "content": base64.b64encode(content).decode("ascii"),
                "encoding": "base64",
            },
            retry_safe=True,
        )

    def _create_tree(
        self,
        repository: str,
        base_tree: str,
        entries: list[dict[str, str]],
    ) -> dict[str, Any]:
        return self._post_json(
            repository,
            "/git/trees",
            {"base_tree": base_tree, "tree": entries},
            retry_safe=True,
        )

    def _create_commit(
        self,
        repository: str,
        *,
        message: str,
        tree: str,
        parent: str,
        author: dict[str, str],
        committer: dict[str, str],
    ) -> dict[str, Any]:
        return self._post_json(
            repository,
            "/git/commits",
            {
                "message": message,
                "tree": tree,
                "parents": [parent],
                "author": author,
                "committer": committer,
            },
            retry_safe=True,
        )

    def _create_branch_ref(
        self, repository: str, branch: str, commit_sha: str
    ) -> dict[str, Any]:
        path = self._repository_path(repository)
        branch_path = f"{path}/branches/{quote(branch, safe='/')}"
        try:
            existing = self._get_json(branch_path)
        except GitHubAPIError as exc:
            if exc.status_code != 404:
                raise
        else:
            current_sha = (
                existing.get("commit", {}).get("sha")
                if isinstance(existing, dict)
                and isinstance(existing.get("commit"), dict)
                else None
            )
            if current_sha == commit_sha:
                return existing
            raise GitHubAPIError(
                "A GitHub branch with this name already points to another commit"
            )

        try:
            return self._post_json(
                repository,
                "/git/refs",
                {"ref": f"refs/heads/{branch}", "sha": commit_sha},
                retry_safe=False,
            )
        except GitHubAPIError:
            # A concurrent publisher may have created the same ref.
            existing = self._get_json(branch_path)
            current_sha = (
                existing.get("commit", {}).get("sha")
                if isinstance(existing, dict)
                and isinstance(existing.get("commit"), dict)
                else None
            )
            if current_sha == commit_sha:
                return existing
            raise

    def create_pull_request(
        self,
        repository: str,
        *,
        title: str,
        body: str,
        head: str,
        base: str,
    ) -> dict[str, Any]:
        path = self._repository_path(repository)
        metadata = self.get_repository(repository)
        permissions = metadata.get("permissions")
        if not isinstance(permissions, dict) or permissions.get("push") is not True:
            raise GitHubPermissionError(
                "The GitHub token must have repository write access"
            )
        owner = repository.split("/", 1)[0]
        existing = self.list_pull_requests(
            repository,
            state="all",
            head=f"{owner}:{head}",
            base=base,
        )
        if len(existing) > 1:
            raise GitHubAPIError(
                "More than one open pull request already exists for this branch"
            )
        if existing:
            return existing[0]
        try:
            response = self._request(
                "POST",
                f"{path}/pulls",
                payload={"title": title, "body": body, "head": head, "base": base},
                retry_safe=False,
            )
        except GitHubAPIError:
            # A timed-out create may have succeeded; reconcile by branch identity.
            if not isinstance(head, str) or not head:
                raise
            candidates = self.list_pull_requests(
                repository,
                state="all",
                head=f"{owner}:{head}",
                base=base,
            )
            if len(candidates) == 1:
                return candidates[0]
            raise
        try:
            value = response.json()
        except ValueError as exc:
            raise GitHubAPIError("GitHub pull request response is invalid") from exc
        if not isinstance(value, dict):
            raise GitHubAPIError("GitHub pull request response is invalid")
        return value

    @classmethod
    def from_settings(cls, config: Settings) -> "GitHubClient":
        return cls(
            config.github_api_url,
            config.github_token.get_secret_value(),
            config.github_allowed_repositories,
            timeout_seconds=config.github_timeout_seconds,
            max_retries=config.github_max_retries,
        )
