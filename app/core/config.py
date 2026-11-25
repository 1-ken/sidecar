from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import EmailStr, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AppEnv = Literal["dev", "test", "prod"]
ApprovalMode = Literal["postiz_draft", "sidecar"]
NotifyChannel = Literal["email", "telegram", "slack"]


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
    static_api_key: SecretStr | None = None
    login_rate_limit_per_minute: int = Field(default=10, ge=1, le=1000)

    anthropic_api_key: SecretStr
    claude_model: str = Field(default="claude-sonnet-5-5", min_length=3)

    google_credentials_file: str = "/run/secrets/google.json"
    drive_poll_seconds: int = Field(default=60, ge=5, le=86400)
    max_media_bytes: int = Field(default=150 * 1024 * 1024, ge=1024)

    postiz_base_url: str = "http://host.docker.internal:4007/api/public/v1"
    postiz_ui_url: str = "http://localhost:4007"
    postiz_api_key: SecretStr
    postiz_create_post_max_per_hour: int = Field(default=30, ge=1, le=10000)

    approval_mode: ApprovalMode = "postiz_draft"
    notify_channel: NotifyChannel = "email"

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

    @field_validator("postiz_api_key", "anthropic_api_key", "admin_password")
    @classmethod
    def _validate_non_empty_secret(cls, v: SecretStr) -> SecretStr:
        if not v.get_secret_value().strip():
            msg = "Required secret environment variable must not be empty"
            raise ValueError(msg)
        return v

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
