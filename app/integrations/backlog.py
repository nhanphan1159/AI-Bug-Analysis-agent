import hashlib
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.schemas.backlog import (
    BacklogAnalysisInputResult,
    BacklogAttachmentReference,
    BacklogComment,
    BacklogIssueBundle,
    BacklogIssueReference,
)
from app.schemas.bug_report import BugAnalysisInput
from app.services.fix_artifact_store import ArtifactStoreError, FixArtifactStore
from app.services.repository_service import validate_source_folder


logger = logging.getLogger(__name__)
_ISSUE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_ANALYSIS_DESCRIPTION_LIMIT = 20000


class BacklogError(RuntimeError):
    """Base error for Backlog integration failures."""


class BacklogConfigurationError(BacklogError):
    """Backlog credentials or endpoint configuration is missing or invalid."""


class BacklogAPIError(BacklogError):
    """A Backlog API request failed."""


class BacklogInputError(BacklogError):
    """A Backlog issue cannot be converted into a Phase 1 input."""


class BacklogDuplicateError(BacklogError):
    """An issue was already processed with a different input."""


def _validate_base_url(base_url: str) -> str:
    parsed = urlsplit(base_url.strip())
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or (parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1"})
    ):
        raise BacklogConfigurationError(
            "Backlog base URL must be an HTTPS URL without credentials or query parameters"
        )
    if parsed.path not in {"", "/"}:
        raise BacklogConfigurationError(
            "Backlog base URL must not include a path"
        )
    return f"{parsed.scheme}://{parsed.netloc}"


class BacklogClient:
    """Read-only client for the documented Backlog REST API v2 endpoints."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout_seconds: int = 15,
        max_retries: int = 3,
        max_comment_pages: int = 50,
        max_attachment_bytes: int = 20 * 1024 * 1024,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.base_url = _validate_base_url(base_url)
        if not api_key:
            raise BacklogConfigurationError("Backlog API key is not configured")
        self.max_retries = max_retries
        self.max_comment_pages = max_comment_pages
        self.max_attachment_bytes = max_attachment_bytes
        self._sleep = sleep
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
            headers={"Backlog-API-Key": api_key},
        )

    def __enter__(self) -> "BacklogClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                return min(30.0, max(0.0, float(retry_after)))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    return min(
                        30.0,
                        max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds()),
                    )
                except (TypeError, ValueError, OverflowError):
                    pass
        return min(0.25 * (2**attempt), 5.0)

    def _get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        url = f"{self.base_url}/api/v2/{path.lstrip('/')}"
        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.get(url, params=params)
            except httpx.TimeoutException as exc:
                if attempt >= self.max_retries:
                    raise BacklogAPIError("Backlog API request timed out") from exc
                self._sleep(min(0.25 * (2**attempt), 5.0))
                continue
            except httpx.TransportError as exc:
                if attempt >= self.max_retries:
                    raise BacklogAPIError("Backlog API request failed") from exc
                self._sleep(min(0.25 * (2**attempt), 5.0))
                continue

            if (
                response.status_code in _RETRYABLE_STATUS_CODES
                and attempt < self.max_retries
            ):
                self._sleep(self._retry_delay(response, attempt))
                continue
            if response.is_error:
                logger.warning(
                    "Backlog API returned HTTP %s", response.status_code
                )
                raise BacklogAPIError(
                    f"Backlog API request failed with HTTP {response.status_code}"
                )
            return response
        raise BacklogAPIError("Backlog API request failed after retries")

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        try:
            return self._get(path, params).json()
        except ValueError as exc:
            raise BacklogAPIError("Backlog API returned invalid JSON") from exc

    @staticmethod
    def _issue_path(issue_id_or_key: str) -> str:
        if not _ISSUE_ID.fullmatch(issue_id_or_key):
            raise BacklogInputError("Backlog issue ID or key is invalid")
        return f"issues/{quote(issue_id_or_key, safe='-_')}"

    def get_issue(self, issue_id_or_key: str) -> dict[str, Any]:
        value = self._get_json(self._issue_path(issue_id_or_key))
        if not isinstance(value, dict):
            raise BacklogAPIError("Backlog issue response is invalid")
        return value

    def get_project(self, project_id_or_key: str | int) -> dict[str, Any]:
        value = self._get_json(f"projects/{quote(str(project_id_or_key), safe='-_')}")
        if not isinstance(value, dict):
            raise BacklogAPIError("Backlog project response is invalid")
        return value

    def get_comments(self, issue_id_or_key: str) -> list[dict[str, Any]]:
        path = f"{self._issue_path(issue_id_or_key)}/comments"
        result: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        min_id = 0
        for _ in range(self.max_comment_pages):
            page = self._get_json(
                path,
                {"count": 100, "order": "asc", **({"minId": min_id} if min_id else {})},
            )
            if not isinstance(page, list) or any(
                not isinstance(comment, dict) for comment in page
            ):
                raise BacklogAPIError("Backlog comment response is invalid")
            if not page:
                return result
            for comment in page:
                comment_id = comment.get("id")
                if not isinstance(comment_id, int) or comment_id < 1:
                    raise BacklogAPIError("Backlog comment ID is invalid")
                if comment_id in seen_ids:
                    raise BacklogAPIError("Backlog comment pagination repeated an item")
                seen_ids.add(comment_id)
                result.append(comment)
            if len(page) < 100:
                return result
            min_id = max(int(comment["id"]) for comment in page) + 1
        raise BacklogAPIError("Backlog comment pagination exceeded its configured limit")

    def get_attachments(self, issue_id_or_key: str) -> list[dict[str, Any]]:
        value = self._get_json(f"{self._issue_path(issue_id_or_key)}/attachments")
        if not isinstance(value, list) or any(
            not isinstance(item, dict) for item in value
        ):
            raise BacklogAPIError("Backlog attachment response is invalid")
        return value

    def download_attachment(
        self, issue_id_or_key: str, attachment_id: int
    ) -> tuple[bytes, str | None]:
        if attachment_id < 1:
            raise BacklogInputError("Backlog attachment ID is invalid")
        url = (
            f"{self.base_url}/api/v2/"
            f"{self._issue_path(issue_id_or_key)}/attachments/{attachment_id}"
        )
        for attempt in range(self.max_retries + 1):
            try:
                with self._client.stream("GET", url) as response:
                    if (
                        response.status_code in _RETRYABLE_STATUS_CODES
                        and attempt < self.max_retries
                    ):
                        self._sleep(self._retry_delay(response, attempt))
                        continue
                    if response.is_error:
                        raise BacklogAPIError(
                            "Backlog attachment request failed with "
                            f"HTTP {response.status_code}"
                        )
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > self.max_attachment_bytes:
                            raise BacklogInputError(
                                "Backlog attachment exceeds the configured download size limit"
                            )
                        chunks.append(chunk)
                    return b"".join(chunks), response.headers.get("Content-Type")
            except httpx.TimeoutException as exc:
                if attempt >= self.max_retries:
                    raise BacklogAPIError(
                        "Backlog attachment request timed out"
                    ) from exc
                self._sleep(min(0.25 * (2**attempt), 5.0))
            except httpx.TransportError as exc:
                if attempt >= self.max_retries:
                    raise BacklogAPIError(
                        "Backlog attachment request failed"
                    ) from exc
                self._sleep(min(0.25 * (2**attempt), 5.0))
        raise BacklogAPIError("Backlog attachment request failed after retries")


class BacklogIntegrationService:
    def __init__(
        self,
        config: Settings,
        *,
        artifacts: FixArtifactStore | None = None,
        client_factory: Callable[..., BacklogClient] = BacklogClient,
    ):
        self.config = config
        self.artifacts = artifacts or FixArtifactStore(config.workspace_dir)
        self.client_factory = client_factory

    def _client(self) -> BacklogClient:
        if not self.config.backlog_base_url.strip():
            raise BacklogConfigurationError("BACKLOG_BASE_URL is not configured")
        return self.client_factory(
            self.config.backlog_base_url,
            self.config.backlog_api_key.get_secret_value(),
            timeout_seconds=self.config.backlog_timeout_seconds,
            max_retries=self.config.backlog_max_retries,
            max_comment_pages=self.config.backlog_max_comment_pages,
            max_attachment_bytes=self.config.backlog_max_attachment_bytes,
        )

    def get_issue(self, issue_id_or_key: str) -> BacklogIssueBundle:
        with self._client() as client:
            raw_issue = client.get_issue(issue_id_or_key)
            issue_key = raw_issue.get("issueKey")
            issue_id = raw_issue.get("id")
            project_id = raw_issue.get("projectId")
            summary = raw_issue.get("summary")
            if (
                not isinstance(issue_key, str)
                or not isinstance(issue_id, int)
                or not isinstance(project_id, int)
                or not isinstance(summary, str)
            ):
                raise BacklogAPIError("Backlog issue is missing required fields")
            if not summary.strip() or len(summary) > 500:
                raise BacklogInputError(
                    "Backlog issue summary does not fit the Phase 1 title limit"
                )
            project = client.get_project(project_id)
            project_key = project.get("projectKey")
            if not isinstance(project_key, str) or not project_key:
                project_key = issue_key.partition("-")[0]
            if not project_key:
                raise BacklogAPIError("Backlog project key is missing")

            raw_comments = client.get_comments(issue_id_or_key)
            raw_attachments = client.get_attachments(issue_id_or_key)

        comments: list[BacklogComment] = []
        for item in raw_comments:
            user = item.get("createdUser")
            comments.append(
                BacklogComment(
                    id=item["id"],
                    content=item.get("content") or "",
                    author=(user.get("name") or user.get("userId"))
                    if isinstance(user, dict)
                    else None,
                    created_at=item.get("created"),
                )
            )

        attachments: list[BacklogAttachmentReference] = []
        for item in raw_attachments:
            attachment_id = item.get("id")
            name = item.get("name")
            size = item.get("size")
            if (
                not isinstance(attachment_id, int)
                or not isinstance(name, str)
                or not isinstance(size, int)
            ):
                raise BacklogAPIError("Backlog attachment metadata is invalid")
            attachments.append(
                BacklogAttachmentReference(
                    id=attachment_id,
                    name=name,
                    size=size,
                    download_path=(
                        f"/api/backlog/issues/{quote(issue_id_or_key, safe='-_')}"
                        f"/attachments/{attachment_id}"
                    ),
                )
            )

        metadata = {
            key: raw_issue.get(key)
            for key in (
                "issueType",
                "status",
                "priority",
                "category",
                "versions",
                "milestone",
                "created",
                "updated",
                "customFields",
            )
            if key in raw_issue
        }
        for key in ("assignee", "createdUser", "updatedUser"):
            user = raw_issue.get(key)
            if isinstance(user, dict):
                metadata[key] = {
                    field: user[field]
                    for field in ("id", "userId", "name", "roleType")
                    if field in user
                }
        try:
            return BacklogIssueBundle(
                issue_id=issue_id,
                issue_key=issue_key,
                issue_url=f"{self.config.backlog_base_url.rstrip('/')}/view/{quote(issue_key, safe='-_')}",
                project_id=project_id,
                project_key=project_key,
                project_name=project.get("name"),
                summary=summary,
                description=raw_issue.get("description") or "",
                metadata=metadata,
                comments=comments,
                attachments=attachments,
            )
        except ValidationError as exc:
            raise BacklogAPIError("Backlog issue response failed validation") from exc

    @staticmethod
    def _format_description(issue: BacklogIssueBundle) -> str:
        parts = [issue.description.strip()]
        comment_lines = [
            f"- [{comment.created_at or 'date unknown'}] "
            f"{comment.author or 'unknown'}: {comment.content}"
            for comment in issue.comments
            if comment.content.strip()
        ]
        if comment_lines:
            parts.extend(["Backlog comments:", *comment_lines])
        description = "\n\n".join(part for part in parts if part)
        if not description:
            raise BacklogInputError(
                "Backlog issue has no description or comments to analyze"
            )
        if len(description) > _ANALYSIS_DESCRIPTION_LIMIT:
            raise BacklogInputError(
                "Backlog issue description and comments exceed the Phase 1 input limit"
            )
        return description

    def _artifact_identity(self, issue_id_or_key: str) -> str:
        identity = (
            f"{self.config.backlog_base_url.rstrip('/').casefold()}:"
            f"{issue_id_or_key.casefold()}"
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def prepare_analysis_input(
        self, issue_id_or_key: str, repo_path: str
    ) -> BacklogAnalysisInputResult:
        repo = validate_source_folder(Path(repo_path))
        artifact_id = self._artifact_identity(issue_id_or_key)
        with self.artifacts.lock("backlog-inputs", artifact_id):
            path = self.artifacts.artifact_path(
                "backlog-inputs", artifact_id, "analysis-input.json"
            )
            if path.exists():
                stored = BacklogAnalysisInputResult.model_validate(
                    self.artifacts.read_json(path)
                )
                if Path(stored.phase1_input.repo_path).resolve() != repo:
                    raise BacklogDuplicateError(
                        "This Backlog issue was already processed for a different repository"
                    )
                return stored.model_copy(
                    update={"processing_status": "already_processed"}
                )

            issue = self.get_issue(issue_id_or_key)
            result = BacklogAnalysisInputResult(
                processing_status="processed",
                phase1_input=BugAnalysisInput(
                    title=issue.summary,
                    description=self._format_description(issue),
                    repo_path=str(repo),
                ),
                source_issue=BacklogIssueReference(
                    issue_id=issue.issue_id,
                    issue_key=issue.issue_key,
                    issue_url=issue.issue_url,
                    project_key=issue.project_key,
                ),
                comments=issue.comments,
                attachments=issue.attachments,
                issue_metadata=issue.metadata,
            )
            self.artifacts.write_json(
                "backlog-inputs",
                artifact_id,
                "analysis-input.json",
                result.model_dump(mode="json"),
            )
            return result

    def download_attachment(
        self, issue_id_or_key: str, attachment_id: int
    ) -> tuple[bytes, str | None]:
        with self._client() as client:
            return client.download_attachment(issue_id_or_key, attachment_id)
