
import os
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ai_model: str = "gemini/gemini-3.5-flash-lite"
    ai_api_key: SecretStr = SecretStr("")

    max_video_frames: int = Field(default=8, ge=2, le=24)
    max_source_files: int = Field(default=10, ge=1, le=30)
    max_file_chars: int = Field(default=6000, ge=256, le=20000)
    max_scan_files: int = Field(default=5000, ge=1, le=50000)
    max_file_bytes: int = Field(default=512000, ge=1024, le=2000000)
    max_video_seconds: int = Field(default=600, ge=1, le=3600)
    llm_timeout: int = Field(default=120, ge=1, le=600)
    max_context_chars: int = Field(default=30000, ge=5000, le=100000)
    test_timeout_seconds: int = Field(default=180, ge=1, le=1800)
    max_test_output_chars: int = Field(default=12000, ge=1024, le=100000)

    backlog_base_url: str = ""
    backlog_api_key: SecretStr = SecretStr("")
    backlog_timeout_seconds: int = Field(default=15, ge=1, le=120)
    backlog_max_retries: int = Field(default=3, ge=0, le=8)
    backlog_max_comment_pages: int = Field(default=50, ge=1, le=500)
    backlog_max_attachment_bytes: int = Field(default=20971520, ge=1024, le=104857600)

    github_api_url: str = "https://api.github.com"
    github_token: SecretStr = SecretStr("")
    github_allowed_repositories: str = ""
    github_timeout_seconds: int = Field(default=15, ge=1, le=120)
    github_max_retries: int = Field(default=3, ge=0, le=8)
    github_commit_name: str = "AI Bug Analysis Agent"
    github_commit_email: str = "ai-bug-analysis-agent@users.noreply.github.com"

    mcp_transport: Literal["stdio", "streamable-http"] = "stdio"
    mcp_host: str = "127.0.0.1"
    mcp_port: int = Field(default=8001, ge=1, le=65535)
    mcp_auth_token: SecretStr = SecretStr("")
    mcp_allow_local_sensitive_tools: bool = False
    mcp_reviewer_id: str = ""
    mcp_allowed_repo_roots: str = ""

    app_env: str = "development"
    workflow_checkpointer: Literal["sqlite", "postgres"] = "sqlite"
    workflow_database_url: SecretStr = SecretStr("")
    workflow_sqlite_path: Path = Path("workspace/workflows.sqlite")
    workflow_reviewer_id: str = ""
    workflow_approval_token: SecretStr = SecretStr("")
    workflow_max_debate_rounds: int = Field(default=4, ge=1, le=8)
    workflow_max_repair_attempts: int = Field(default=3, ge=0, le=5)
    sentry_dsn: SecretStr = SecretStr("")

    workspace_dir: Path = Path("workspace")
    worktree_root: Path = Path.home() / ".ai-bug-analysis-agent" / "worktrees"
    api_allowed_repo_roots: str = ""
    api_protected_branches: str = "main,master"

    @model_validator(mode="before")
    @classmethod
    def load_secret_files(cls, values):
        if not isinstance(values, dict):
            return values
        values = dict(values)
        secret_fields = {
            "AI_API_KEY_FILE": "ai_api_key",
            "BACKLOG_API_KEY_FILE": "backlog_api_key",
            "GITHUB_TOKEN_FILE": "github_token",
            "MCP_AUTH_TOKEN_FILE": "mcp_auth_token",
            "WORKFLOW_DATABASE_URL_FILE": "workflow_database_url",
            "WORKFLOW_APPROVAL_TOKEN_FILE": "workflow_approval_token",
            "SENTRY_DSN_FILE": "sentry_dsn",
        }
        for env_name, field_name in secret_fields.items():
            path = (
                values.get(env_name)
                or values.get(env_name.lower())
                or os.environ.get(env_name)
            )
            if not path:
                continue
            try:
                values[field_name] = Path(path).expanduser().read_text(
                    encoding="utf-8"
                ).strip()
            except OSError as exc:
                raise ValueError(
                    f"{env_name} points to an unreadable secret file"
                ) from exc
        return values

    @model_validator(mode="after")
    def validate_production_settings(self):
        production = self.app_env.casefold() in {"production", "prod"}
        if self.workflow_checkpointer == "postgres" and not (
            self.workflow_database_url.get_secret_value()
        ):
            raise ValueError(
                "WORKFLOW_DATABASE_URL is required for PostgreSQL checkpoints"
            )
        if production:
            if self.workflow_checkpointer != "postgres":
                raise ValueError(
                    "Production requires WORKFLOW_CHECKPOINTER=postgres"
                )
            if not self.workflow_reviewer_id.strip():
                raise ValueError("WORKFLOW_REVIEWER_ID is required in production")
            if not self.workflow_approval_token.get_secret_value():
                raise ValueError(
                    "WORKFLOW_APPROVAL_TOKEN is required in production"
                )
            if not self.github_token.get_secret_value():
                raise ValueError("GITHUB_TOKEN is required in production")
            if not self.github_allowed_repositories.strip():
                raise ValueError(
                    "GITHUB_ALLOWED_REPOSITORIES is required in production"
                )
        if (
            self.mcp_transport == "streamable-http"
            and not self.mcp_auth_token.get_secret_value()
        ):
            raise ValueError(
                "MCP_AUTH_TOKEN is required for Streamable HTTP"
            )
        return self


settings = Settings()
