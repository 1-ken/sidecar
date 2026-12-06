"""Allow bluesky on brand_channels.platform.

Revision ID: 0003_add_bluesky_platform
Revises: 0002_brand_automation_settings
Create Date: 2026-12-02 17:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003_add_bluesky_platform"
down_revision: str | None = "0002_brand_automation_settings"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_brand_channels_platform", "brand_channels", type_="check")
    op.create_check_constraint(
        "ck_brand_channels_platform",
        "brand_channels",
        "platform IN ('facebook', 'instagram', 'bluesky')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_brand_channels_platform", "brand_channels", type_="check")
    op.create_check_constraint(
        "ck_brand_channels_platform",
        "brand_channels",
        "platform IN ('facebook', 'instagram')",
    )
