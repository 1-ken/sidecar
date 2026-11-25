from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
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
            "platform IN ('facebook', 'instagram')",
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
