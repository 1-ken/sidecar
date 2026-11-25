"""Initial schema: users, brands, brand_channels, assets, captions, job_events.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-25 07:50:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONBType = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("password_hash", sa.String(length=512), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    op.create_table(
        "brands",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("slug", sa.String(length=120), nullable=False),
        sa.Column("guide", JSONBType, nullable=False),
        sa.Column("drive_inbox_folder_id", sa.String(length=255), nullable=False),
        sa.Column("drive_processed_folder_id", sa.String(length=255), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_brands_slug", "brands", ["slug"], unique=True)
    op.create_index("ix_brands_is_active", "brands", ["is_active"], unique=False)

    op.create_table(
        "brand_channels",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "brand_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("brands.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("postiz_integration_id", sa.String(length=255), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "brand_id",
            "platform",
            name="uq_brand_channels_brand_platform",
        ),
        sa.CheckConstraint(
            "platform IN ('facebook', 'instagram')",
            name="ck_brand_channels_platform",
        ),
    )
    op.create_index("ix_brand_channels_brand_id", "brand_channels", ["brand_id"])

    op.create_table(
        "assets",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "brand_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("brands.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("drive_file_id", sa.String(length=255), nullable=False),
        sa.Column("filename", sa.String(length=512), nullable=False),
        sa.Column("mime_type", sa.String(length=128), nullable=False),
        sa.Column("media_type", sa.String(length=16), nullable=False),
        sa.Column("intent", JSONBType, nullable=False),
        sa.Column("analysis", sa.Text(), nullable=True),
        sa.Column("postiz_media", JSONBType, nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "approved_by",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "brand_id",
            "drive_file_id",
            name="uq_assets_brand_drive_file",
        ),
        sa.CheckConstraint(
            "media_type IN ('image', 'video')",
            name="ck_assets_media_type",
        ),
        sa.CheckConstraint(
            "status IN ('ingested', 'analyzing', 'captioning', 'pending_approval', "
            "'approved', 'rejected', 'submitted', 'failed')",
            name="ck_assets_status",
        ),
    )
    op.create_index("ix_assets_brand_id", "assets", ["brand_id"])
    op.create_index("ix_assets_status", "assets", ["status"])
    op.create_index("ix_assets_approved_by", "assets", ["approved_by"])
    op.create_index("ix_assets_status_created_at", "assets", ["status", "created_at"])

    op.create_table(
        "captions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "asset_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("assets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("postiz_post_id", sa.String(length=255), nullable=True),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "attempts",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "asset_id",
            "platform",
            "version",
            name="uq_captions_asset_platform_version",
        ),
        sa.CheckConstraint(
            "platform IN ('facebook', 'instagram')",
            name="ck_captions_platform",
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'approved', 'submitted', 'failed')",
            name="ck_captions_status",
        ),
    )
    op.create_index("ix_captions_asset_id", "captions", ["asset_id"])
    op.create_index("ix_captions_status", "captions", ["status"])
    op.create_index("ix_captions_postiz_post_id", "captions", ["postiz_post_id"])

    op.create_table(
        "job_events",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("kind", sa.String(length=100), nullable=False),
        sa.Column("ref_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("level", sa.String(length=16), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("payload", JSONBType, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_job_events_kind", "job_events", ["kind"])
    op.create_index("ix_job_events_ref_id", "job_events", ["ref_id"])
    op.create_index("ix_job_events_level", "job_events", ["level"])
    op.create_index("ix_job_events_ref_created", "job_events", ["ref_id", "created_at"])


def downgrade() -> None:
    op.drop_table("job_events")
    op.drop_table("captions")
    op.drop_table("assets")
    op.drop_table("brand_channels")
    op.drop_table("brands")
    op.drop_table("users")
