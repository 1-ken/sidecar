from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, Field, field_validator

from app.assets.state import AssetStatus, Platform


class CaptionEditRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=63206)


class ApproveAssetRequest(BaseModel):
    captions: dict[Platform, str] | None = None
    scheduled_for: datetime | None = None
    # When True (and scheduled_for is None), submit resolves via Postiz find-slot.
    use_channel_timeslot: bool = True

    @field_validator("scheduled_for")
    @classmethod
    def _ensure_utc(cls, v: datetime | None) -> datetime | None:
        if v is None:
            return None
        if v.tzinfo is None:
            return v.replace(tzinfo=UTC)
        return v.astimezone(UTC)


class RejectAssetRequest(BaseModel):
    reason: str = Field(..., min_length=1, max_length=1000)


class ApprovalActionResponse(BaseModel):
    asset_id: uuid.UUID
    action: str
    status: AssetStatus
    message: str
