"""Allow bluesky on captions.platform.

Revision ID: 0004_captions_bluesky_platform
Revises: 0003_add_bluesky_platform
Create Date: 2026-12-03 19:40:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004_captions_bluesky_platform"
down_revision: str | None = "0003_add_bluesky_platform"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_captions_platform", "captions", type_="check")
    op.create_check_constraint(
        "ck_captions_platform",
        "captions",
        "platform IN ('facebook', 'instagram', 'bluesky')",
    )


def downgrade() -> None:
    op.drop_constraint("ck_captions_platform", "captions", type_="check")
    op.create_check_constraint(
        "ck_captions_platform",
        "captions",
        "platform IN ('facebook', 'instagram')",
    )
