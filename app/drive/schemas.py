from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class BrandDriveStatus(BaseModel):
    brand_id: uuid.UUID
    slug: str
    name: str
    inbox_folder_id: str
    processed_folder_id: str
    configured: bool
    inbox_reachable: bool = False
    inbox_media_count: int | None = None
    processed_reachable: bool = False
    error: str | None = None


class DriveStatusResponse(BaseModel):
    drive_enabled: bool
    credentials_found: bool
    credentials_path: str
    service_account_email: str | None = None
    project_id: str | None = None
    credentials_error: str | None = None
    brands: list[BrandDriveStatus] = Field(default_factory=list)


class DriveFoldersUpdateResponse(BaseModel):
    brand_id: uuid.UUID
    slug: str
    name: str
    inbox_folder_id: str
    processed_folder_id: str
    inbox_reachable: bool
    inbox_media_count: int | None = None
    processed_reachable: bool
    folder_check_error: str | None = None


class SyncedDriveAssetRead(BaseModel):
    asset_id: uuid.UUID
    brand_id: uuid.UUID
    filename: str
    drive_file_id: str
    media_type: str
    status: str
    analysis: str | None = None
    caption_facebook: str | None = None
    caption_instagram: str | None = None
    error: str | None = None
    updated_at: datetime


class DriveSyncNowResponse(BaseModel):
    ingested_count: int
    processed_count: int
    assets: list[SyncedDriveAssetRead] = Field(default_factory=list)
