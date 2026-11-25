from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.assets.state import Platform

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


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
    platform: Literal["facebook", "instagram"]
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
    channels: list[BrandChannelInput] = Field(..., min_length=1, max_length=2)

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
    drive_inbox_folder_id: str = Field(..., min_length=1, max_length=255)
    drive_processed_folder_id: str = Field(..., min_length=1, max_length=255)
    is_active: bool = True

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, v: str) -> str:
        normalized = v.strip().lower()
        if not _SLUG_RE.match(normalized):
            msg = "slug must be lowercase alphanumeric with hyphens (e.g. 'my-brand')"
            raise ValueError(msg)
        return normalized


class BrandUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    slug: str | None = Field(default=None, min_length=2, max_length=120)
    guide: BrandGuide | None = None
    drive_inbox_folder_id: str | None = Field(default=None, min_length=1, max_length=255)
    drive_processed_folder_id: str | None = Field(default=None, min_length=1, max_length=255)
    is_active: bool | None = None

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


class BrandRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    slug: str
    guide: BrandGuide
    drive_inbox_folder_id: str
    drive_processed_folder_id: str
    is_active: bool
    channels: list[BrandChannelRead] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class PostizChannelDiscoveryItem(BaseModel):
    id: str
    name: str
    identifier: str
    supported_platform: Literal["facebook", "instagram"] | None
    disabled: bool
    profile: str | None = None
    picture: str | None = None
    currently_mapped: bool = False
