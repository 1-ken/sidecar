from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.assets.state import AssetStatus, CaptionStatus, EventLevel
from app.core.db import Base, JSONBVariant, TimestampMixin, UUIDPrimaryKeyMixin


class Asset(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "assets"
    __table_args__ = (
        UniqueConstraint("brand_id", "drive_file_id", name="uq_assets_brand_drive_file"),
        CheckConstraint("media_type IN ('image', 'video')", name="ck_assets_media_type"),
        CheckConstraint(
            "status IN ('ingested', 'analyzing', 'captioning', 'pending_approval', "
            "'approved', 'rejected', 'submitted', 'failed')",
            name="ck_assets_status",
        ),
        Index("ix_assets_status_created_at", "status", "created_at"),
    )

    brand_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("brands.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    drive_file_id: Mapped[str] = mapped_column(String(255), nullable=False)
    filename: Mapped[str] = mapped_column(String(512), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    media_type: Mapped[str] = mapped_column(String(16), nullable=False)
    intent: Mapped[dict[str, Any]] = mapped_column(
        JSONBVariant,
        nullable=False,
        default=dict,
    )
    analysis: Mapped[str | None] = mapped_column(Text, nullable=True)
    postiz_media: Mapped[dict[str, Any] | None] = mapped_column(JSONBVariant, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=AssetStatus.INGESTED.value,
        index=True,
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    approved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    captions: Mapped[list[Caption]] = relationship(
        "Caption",
        back_populates="asset",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by="Caption.version.desc()",
    )


class Caption(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "captions"
    __table_args__ = (
        UniqueConstraint(
            "asset_id",
            "platform",
            "version",
            name="uq_captions_asset_platform_version",
        ),
        CheckConstraint(
            "platform IN ('facebook', 'instagram', 'bluesky')",
            name="ck_captions_platform",
        ),
        CheckConstraint(
            "status IN ('draft', 'approved', 'submitted', 'failed')",
            name="ck_captions_status",
        ),
    )

    asset_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("assets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=CaptionStatus.DRAFT.value,
        index=True,
    )
    postiz_post_id: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        index=True,
    )
    scheduled_for: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    asset: Mapped[Asset] = relationship("Asset", back_populates="captions")


class JobEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "job_events"
    __table_args__ = (Index("ix_job_events_ref_created", "ref_id", "created_at"),)

    kind: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    ref_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    level: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=EventLevel.INFO.value,
        index=True,
    )
    message: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONBVariant,
        nullable=False,
        default=dict,
    )
