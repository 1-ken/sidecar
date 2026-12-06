from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import EmailStr, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnv = Literal["dev", "test", "prod"]
# Legacy global default; new brands prefer Brand.automation_mode.
# "sidecar" maps to approval_required; "postiz_draft" maps to postiz_draft.
ApprovalMode = Literal["postiz_draft", "sidecar"]
BrandAutomationMode = Literal["approval_required", "auto_schedule", "postiz_draft"]
NotifyChannel = Literal["email", "telegram", "slack"]
AIProvider = Literal["gemini", "claude"]


def default_brand_automation_mode(approval_mode: ApprovalMode) -> BrandAutomationMode:
    """Map legacy global APPROVAL_MODE to per-brand automation_mode defaults."""
    if approval_mode == "postiz_draft":
        return "postiz_draft"
    return "approval_required"


class Settings(BaseSettings):
    """Application configuration loaded strictly from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: AppEnv = "dev"
    log_level: str = "INFO"
    api_prefix: str = "/api/v1"
    cors_origins: str = "http://localhost:3001"
    app_base_url: str = "http://localhost:8000"

    database_url: str = Field(..., min_length=10)

    jwt_secret: SecretStr
    access_token_minutes: int = Field(default=60, ge=1, le=10080)
    approval_link_hours: int = Field(default=72, ge=1, le=720)
    admin_email: EmailStr
    admin_password: SecretStr
    # Machine auth for Postiz Nest proxy (and other service callers).
    # Prefer SIDECAR_SERVICE_TOKEN; STATIC_API_KEY remains as a legacy alias.
    sidecar_service_token: SecretStr | None = None
    static_api_key: SecretStr | None = None
    login_rate_limit_per_minute: int = Field(default=10, ge=1, le=1000)

    analyzer_provider: AIProvider = "gemini"
    caption_provider: AIProvider = "gemini"

    gemini_api_key: SecretStr | None = None
    gemini_model: str = Field(default="gemini-3.5-flash-lite", min_length=3)

    anthropic_api_key: SecretStr | None = None
    claude_model: str = Field(default="claude-sonnet-5-5", min_length=3)

    drive_enabled: bool = True
    postiz_enabled: bool = False
    google_credentials_file: str = "/run/secrets/google.json"
    drive_poll_seconds: int = Field(default=60, ge=5, le=86400)
    # When false, the worker skips Inbox polling; use POST /drive/sync-now or
    # POST /brands/{id}/run for manual/docs-driven dry runs.
    worker_ingest_enabled: bool = True
    max_media_bytes: int = Field(default=150 * 1024 * 1024, ge=1024)

    postiz_base_url: str = "http://host.docker.internal:4007/api/public/v1"
    postiz_ui_url: str = "http://localhost:4007"
    postiz_api_key: SecretStr
    postiz_create_post_max_per_hour: int = Field(default=30, ge=1, le=10000)

    # Deployment default for new brands only; process/submit branch on Brand.automation_mode.
    approval_mode: ApprovalMode = "postiz_draft"
    notify_channel: NotifyChannel = "email"

    @property
    def brand_automation_mode_default(self) -> BrandAutomationMode:
        return default_brand_automation_mode(self.approval_mode)

    smtp_host: str = ""
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = "sidecar@example.com"
    smtp_use_tls: bool = True
    notify_email_to: str = "team@example.com"

    @field_validator("jwt_secret")
    @classmethod
    def _validate_jwt_secret(cls, v: SecretStr) -> SecretStr:
        if len(v.get_secret_value().strip()) < 16:
            msg = "JWT_SECRET must be at least 16 characters long"
            raise ValueError(msg)
        return v

    @field_validator("postiz_api_key", "admin_password")
    @classmethod
    def _validate_non_empty_secret(cls, v: SecretStr) -> SecretStr:
        if not v.get_secret_value().strip():
            msg = "Required secret environment variable must not be empty"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def _validate_ai_provider_keys(self) -> Settings:
        if "gemini" in (self.analyzer_provider, self.caption_provider):
            if self.gemini_api_key is None or not self.gemini_api_key.get_secret_value().strip():
                msg = "GEMINI_API_KEY is required when ANALYZER_PROVIDER or CAPTION_PROVIDER is 'gemini'"
                raise ValueError(msg)
        if "claude" in (self.analyzer_provider, self.caption_provider):
            if (
                self.anthropic_api_key is None
                or not self.anthropic_api_key.get_secret_value().strip()
            ):
                msg = "ANTHROPIC_API_KEY is required when ANALYZER_PROVIDER or CAPTION_PROVIDER is 'claude'"
                raise ValueError(msg)
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def notify_recipients(self) -> list[str]:
        return [item.strip() for item in self.notify_email_to.split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    """Cached singleton settings; fails fast on invalid/missing configuration."""
    return Settings()
