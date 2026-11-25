from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.assets.intent import AssetIntent
from app.assets.state import AssetStatus, CaptionStatus, EventLevel, MediaType, Platform


class CaptionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    asset_id: uuid.UUID
    platform: Platform
    text: str
    version: int
    status: CaptionStatus
    postiz_post_id: str | None = None
    scheduled_for: datetime | None = None
    attempts: int
    error: str | None = None
    created_at: datetime
    updated_at: datetime


class JobEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: str
    ref_id: uuid.UUID | None = None
    level: EventLevel
    message: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class AssetSummaryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    brand_id: uuid.UUID
    drive_file_id: str
    filename: str
    mime_type: str
    media_type: MediaType
    intent: AssetIntent
    status: AssetStatus
    error: str | None = None
    approved_by: uuid.UUID | None = None
    approved_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class AssetDetailRead(AssetSummaryRead):
    analysis: str | None = None
    postiz_media: dict[str, Any] | None = None
    captions: list[CaptionRead] = Field(default_factory=list)
    events: list[JobEventRead] = Field(default_factory=list)


class TriggerJobResponse(BaseModel):
    accepted: bool = True
    message: str
    ingested_count: int | None = None
