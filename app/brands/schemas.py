from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.assets.state import Platform
from app.integrations.drive import extract_drive_folder_id, is_placeholder_folder_id

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_HH_MM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

AutomationMode = Literal["approval_required", "auto_schedule", "postiz_draft"]


def _normalize_drive_folder_id(value: str) -> str:
    """Accept a Drive folder URL or raw ID; persist only the bare folder ID."""
    folder_id = extract_drive_folder_id(value)
    if not folder_id or is_placeholder_folder_id(folder_id):
        msg = (
            "Drive folder must be a folder ID or Drive folder URL "
            "(e.g. https://drive.google.com/drive/folders/...)"
        )
        raise ValueError(msg)
    if len(folder_id) > 255:
        msg = "Drive folder ID is too long"
        raise ValueError(msg)
    return folder_id


def _validate_daily_run_time(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not _HH_MM_RE.match(cleaned):
        msg = "daily_run_time must be HH:MM in 24-hour format (e.g. '08:00')"
        raise ValueError(msg)
    return cleaned


def _validate_timezone(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        msg = "timezone must not be empty"
        raise ValueError(msg)
    try:
        ZoneInfo(cleaned)
    except ZoneInfoNotFoundError as exc:
        msg = f"Invalid IANA timezone '{cleaned}'"
        raise ValueError(msg) from exc
    return cleaned


def _normalize_hashtag(tag: str) -> str:
    cleaned = tag.strip()
    if not cleaned:
        msg = "Hashtag entries must not be empty"
        raise ValueError(msg)
    if not cleaned.startswith("#"):
        cleaned = f"#{cleaned}"
    if " " in cleaned or len(cleaned) < 2:
        msg = f"Invalid hashtag '{tag}'"
        raise ValueError(msg)
    return cleaned


class HashtagRules(BaseModel):
    always: list[str] = Field(default_factory=list)
    pool: list[str] = Field(default_factory=list)

    @field_validator("always", "pool")
    @classmethod
    def _validate_tags(cls, v: list[str]) -> list[str]:
        return [_normalize_hashtag(item) for item in v]


class BrandCaptionExample(BaseModel):
    platform: Literal["facebook", "instagram", "bluesky"]
    caption: str = Field(..., min_length=1, max_length=5000)


class BrandGuide(BaseModel):
    """Validated JSONB schema for brands.guide per Spec §6."""

    voice: str = Field(..., min_length=3, max_length=2000)
    banned_words: list[str] = Field(default_factory=list)
    hashtags: HashtagRules = Field(default_factory=HashtagRules)
    emoji_rules: str = Field(default="", max_length=1000)
    cta_patterns: list[str] = Field(default_factory=list)
    examples: list[BrandCaptionExample] = Field(default_factory=list)

    @field_validator("banned_words", "cta_patterns")
    @classmethod
    def _strip_non_empty(cls, items: list[str]) -> list[str]:
        cleaned = [item.strip() for item in items if item.strip()]
        return cleaned


class BrandChannelInput(BaseModel):
    platform: Platform
    postiz_integration_id: str = Field(..., min_length=1, max_length=255)
    is_active: bool = True


class BrandChannelsUpdateRequest(BaseModel):
    channels: list[BrandChannelInput] = Field(..., min_length=1, max_length=3)

    @field_validator("channels")
    @classmethod
    def _unique_platforms(cls, v: list[BrandChannelInput]) -> list[BrandChannelInput]:
        seen: set[Platform] = set()
        for item in v:
            if item.platform in seen:
                msg = f"Duplicate platform '{item.platform}' in channel mapping payload"
                raise ValueError(msg)
            seen.add(item.platform)
        return v


class BrandChannelRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    brand_id: uuid.UUID
    platform: Platform
    postiz_integration_id: str
    is_active: bool
    created_at: datetime
    updated_at: datetime


class BrandCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    slug: str = Field(..., min_length=2, max_length=120)
    guide: BrandGuide
    # Allow pasted Drive URLs; validators normalize to bare folder IDs.
    drive_inbox_folder_id: str = Field(..., min_length=1, max_length=1024)
    drive_processed_folder_id: str = Field(..., min_length=1, max_length=1024)
    is_active: bool = True
    automation_mode: AutomationMode = "approval_required"
    daily_run_time: str | None = None
    timezone: str = "UTC"
    use_channel_timeslots: bool = True
    max_media_bytes: int | None = Field(default=None, ge=1024)

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, v: str) -> str:
        normalized = v.strip().lower()
        if not _SLUG_RE.match(normalized):
            msg = "slug must be lowercase alphanumeric with hyphens (e.g. 'my-brand')"
            raise ValueError(msg)
        return normalized

    @field_validator("drive_inbox_folder_id", "drive_processed_folder_id")
    @classmethod
    def _normalize_create_drive_folders(cls, v: str) -> str:
        return _normalize_drive_folder_id(v)

    @field_validator("daily_run_time")
    @classmethod
    def _validate_create_daily_run_time(cls, v: str | None) -> str | None:
        return _validate_daily_run_time(v)

    @field_validator("timezone")
    @classmethod
    def _validate_create_timezone(cls, v: str) -> str:
        return _validate_timezone(v)


class BrandUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    slug: str | None = Field(default=None, min_length=2, max_length=120)
    guide: BrandGuide | None = None
    drive_inbox_folder_id: str | None = Field(default=None, min_length=1, max_length=1024)
    drive_processed_folder_id: str | None = Field(default=None, min_length=1, max_length=1024)
    is_active: bool | None = None
    automation_mode: AutomationMode | None = None
    daily_run_time: str | None = None
    timezone: str | None = None
    use_channel_timeslots: bool | None = None
    max_media_bytes: int | None = Field(default=None, ge=1024)

    @field_validator("slug")
    @classmethod
    def _validate_optional_slug(cls, v: str | None) -> str | None:
        if v is None:
            return None
        normalized = v.strip().lower()
        if not _SLUG_RE.match(normalized):
            msg = "slug must be lowercase alphanumeric with hyphens (e.g. 'my-brand')"
            raise ValueError(msg)
        return normalized

    @field_validator("drive_inbox_folder_id", "drive_processed_folder_id")
    @classmethod
    def _normalize_update_drive_folders(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _normalize_drive_folder_id(v)

    @field_validator("daily_run_time")
    @classmethod
    def _validate_update_daily_run_time(cls, v: str | None) -> str | None:
        # Explicit null clears the daily window (continuous poll). Empty string rejected.
        if v is None:
            return None
        return _validate_daily_run_time(v)

    @field_validator("timezone")
    @classmethod
    def _validate_update_timezone(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_timezone(v)


class BrandRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    slug: str
    guide: BrandGuide
    drive_inbox_folder_id: str
    drive_processed_folder_id: str
    is_active: bool
    automation_mode: AutomationMode
    daily_run_time: str | None = None
    timezone: str
    use_channel_timeslots: bool = True
    max_media_bytes: int | None = None
    last_run_at: datetime | None = None
    channels: list[BrandChannelRead] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class BrandRunResponse(BaseModel):
    brand_id: uuid.UUID
    brand_slug: str
    ingested_count: int
    processed_count: int
    last_run_at: datetime


class PostizChannelDiscoveryItem(BaseModel):
    id: str
    name: str
    identifier: str
    supported_platform: Literal["facebook", "instagram", "bluesky"] | None
    disabled: bool
    profile: str | None = None
    picture: str | None = None
    currently_mapped: bool = False
