
from pathlib import Path
from pydantic import Field, SecretStr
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

    app_env: str = "development"

    workspace_dir: Path = Path("workspace")
    worktree_root: Path = Path.home() / ".ai-bug-analysis-agent" / "worktrees"


settings = Settings()
