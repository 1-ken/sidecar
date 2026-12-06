"""Add brands.use_channel_timeslots.

Revision ID: 0005_brand_use_channel_timeslots
Revises: 0004_captions_bluesky_platform
Create Date: 2026-12-05 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_brand_use_channel_timeslots"
down_revision: str | None = "0004_captions_bluesky_platform"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "brands",
        sa.Column(
            "use_channel_timeslots",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )


def downgrade() -> None:
    op.drop_column("brands", "use_channel_timeslots")
