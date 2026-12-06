"""Add brands.max_media_bytes.

Revision ID: 0006_brand_max_media_bytes
Revises: 0005_brand_use_channel_timeslots
Create Date: 2026-12-05 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_brand_max_media_bytes"
down_revision: str | None = "0005_brand_use_channel_timeslots"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "brands",
        sa.Column("max_media_bytes", sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("brands", "max_media_bytes")
