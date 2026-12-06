from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.approvals.schemas import ApproveAssetRequest
from app.approvals.service import approve_asset
from app.assets.models import Asset, Caption
from app.assets.state import AssetStatus, CaptionStatus, MediaType, Platform
from app.core.errors import ValidationDomainError


def test_approve_request_defaults_use_channel_timeslot() -> None:
    payload = ApproveAssetRequest()
    assert payload.use_channel_timeslot is True
    assert payload.scheduled_for is None


def test_approve_request_accepts_manual_scheduled_for() -> None:
    when = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    payload = ApproveAssetRequest(
        scheduled_for=when,
        use_channel_timeslot=False,
    )
    assert payload.scheduled_for == when
    assert payload.use_channel_timeslot is False


@pytest.mark.asyncio
async def test_approve_asset_requires_slot_or_manual_time() -> None:
    session = AsyncMock()
    with pytest.raises(ValidationDomainError, match="scheduled_for"):
        await approve_asset(
            session,
            asset_id=uuid.uuid4(),
            payload=ApproveAssetRequest(
                scheduled_for=None,
                use_channel_timeslot=False,
            ),
            approved_by_user_id=None,
        )


@pytest.mark.asyncio
async def test_approve_asset_sets_manual_scheduled_for() -> None:
    asset_id = uuid.uuid4()
    when = datetime.now(UTC) + timedelta(hours=3)
    cap = Caption(
        id=uuid.uuid4(),
        asset_id=asset_id,
        platform=Platform.BLUESKY.value,
        text="hello",
        version=1,
        status=CaptionStatus.DRAFT.value,
        scheduled_for=None,
    )
    asset = Asset(
        id=asset_id,
        brand_id=uuid.uuid4(),
        drive_file_id="drive-1",
        filename="shot.jpg",
        mime_type="image/jpeg",
        media_type=MediaType.IMAGE.value,
        intent={},
        status=AssetStatus.PENDING_APPROVAL.value,
        captions=[cap],
    )

    session = AsyncMock()
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()

    with patch(
        "app.approvals.service.get_asset_or_404",
        new=AsyncMock(return_value=asset),
    ):
        updated = await approve_asset(
            session,
            asset_id=asset_id,
            payload=ApproveAssetRequest(
                scheduled_for=when,
                use_channel_timeslot=False,
            ),
            approved_by_user_id=None,
        )

    assert updated.status == AssetStatus.APPROVED.value
    assert cap.scheduled_for == when
    assert cap.status == CaptionStatus.APPROVED.value


@pytest.mark.asyncio
async def test_approve_asset_timeslot_clears_stale_scheduled_for() -> None:
    asset_id = uuid.uuid4()
    stale = datetime.now(UTC) + timedelta(minutes=5)
    cap = Caption(
        id=uuid.uuid4(),
        asset_id=asset_id,
        platform=Platform.BLUESKY.value,
        text="hello",
        version=1,
        status=CaptionStatus.DRAFT.value,
        scheduled_for=stale,
    )
    asset = Asset(
        id=asset_id,
        brand_id=uuid.uuid4(),
        drive_file_id="drive-1",
        filename="shot.jpg",
        mime_type="image/jpeg",
        media_type=MediaType.IMAGE.value,
        intent={},
        status=AssetStatus.PENDING_APPROVAL.value,
        captions=[cap],
    )

    session = AsyncMock()
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.refresh = AsyncMock()

    with patch(
        "app.approvals.service.get_asset_or_404",
        new=AsyncMock(return_value=asset),
    ):
        await approve_asset(
            session,
            asset_id=asset_id,
            payload=ApproveAssetRequest(
                scheduled_for=None,
                use_channel_timeslot=True,
            ),
            approved_by_user_id=None,
        )

    assert cap.scheduled_for is None
