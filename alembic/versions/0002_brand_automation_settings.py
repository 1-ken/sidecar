"""Add per-brand automation_mode, daily_run_time, timezone, last_run_at.

Revision ID: 0002_brand_automation_settings
Revises: 0001_initial_schema
Create Date: 2026-12-02 16:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_brand_automation_settings"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "brands",
        sa.Column(
            "automation_mode",
            sa.String(length=32),
            nullable=False,
            server_default="approval_required",
        ),
    )
    op.add_column(
        "brands",
        sa.Column("daily_run_time", sa.String(length=5), nullable=True),
    )
    op.add_column(
        "brands",
        sa.Column(
            "timezone",
            sa.String(length=64),
            nullable=False,
            server_default="UTC",
        ),
    )
    op.add_column(
        "brands",
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_brands_automation_mode",
        "brands",
        "automation_mode IN ('approval_required', 'auto_schedule', 'postiz_draft')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_brands_automation_mode", "brands", type_="check")
    op.drop_column("brands", "last_run_at")
    op.drop_column("brands", "timezone")
    op.drop_column("brands", "daily_run_time")
    op.drop_column("brands", "automation_mode")
