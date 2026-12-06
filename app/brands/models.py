from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base, JSONBVariant, TimestampMixin, UUIDPrimaryKeyMixin


class Brand(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "brands"
    __table_args__ = (
        CheckConstraint(
            "automation_mode IN ('approval_required', 'auto_schedule', 'postiz_draft')",
            name="ck_brands_automation_mode",
        ),
    )

    name: Mapped[str] = mapped_column(String(200), nullable=False)
    slug: Mapped[str] = mapped_column(
        String(120),
        unique=True,
        nullable=False,
        index=True,
    )
    guide: Mapped[dict[str, Any]] = mapped_column(JSONBVariant, nullable=False)
    drive_inbox_folder_id: Mapped[str] = mapped_column(String(255), nullable=False)
    drive_processed_folder_id: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
        index=True,
    )
    automation_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="approval_required",
        server_default=text("'approval_required'"),
    )
    daily_run_time: Mapped[str | None] = mapped_column(String(5), nullable=True)
    timezone: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="UTC",
        server_default=text("'UTC'"),
    )
    use_channel_timeslots: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    max_media_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    channels: Mapped[list[BrandChannel]] = relationship(
        "BrandChannel",
        back_populates="brand",
        cascade="all, delete-orphan",
        lazy="selectin",
    )


class BrandChannel(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "brand_channels"
    __table_args__ = (
        UniqueConstraint("brand_id", "platform", name="uq_brand_channels_brand_platform"),
        CheckConstraint(
            "platform IN ('facebook', 'instagram', 'bluesky')",
            name="ck_brand_channels_platform",
        ),
    )

    brand_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("brands.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    postiz_integration_id: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    brand: Mapped[Brand] = relationship("Brand", back_populates="channels")
