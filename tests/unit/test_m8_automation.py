from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from pydantic import ValidationError

from app.assets.intent import AssetIntent
from app.assets.scheduling import (
    parse_suggested_post_time,
    reconcile_suggested_with_slot,
    resolve_schedule_datetime,
)
from app.assets.state import AssetStatus, assert_transition, can_transition
from app.brands.models import Brand, BrandChannel
from app.brands.schemas import BrandCreateRequest, BrandGuide, BrandUpdateRequest
from app.core.config import default_brand_automation_mode
from app.integrations.postiz import PostizClient, PostizPermanentError
from app.worker.jobs.ingest import brand_should_run_ingest


def _guide() -> BrandGuide:
    return BrandGuide(voice="friendly and clear for Nairobi shoppers")


def test_brand_schema_validates_daily_run_time_and_timezone() -> None:
    ok = BrandCreateRequest(
        name="Savanna Craft",
        slug="savanna-craft",
        guide=_guide(),
        drive_inbox_folder_id="inbox",
        drive_processed_folder_id="processed",
        automation_mode="auto_schedule",
        daily_run_time="08:30",
        timezone="Africa/Nairobi",
    )
    assert ok.daily_run_time == "08:30"
    assert ok.timezone == "Africa/Nairobi"

    with pytest.raises(ValidationError):
        BrandCreateRequest(
            name="Bad",
            slug="bad-brand",
            guide=_guide(),
            drive_inbox_folder_id="inbox",
            drive_processed_folder_id="processed",
            daily_run_time="25:00",
        )

    with pytest.raises(ValidationError):
        BrandCreateRequest(
            name="Bad",
            slug="bad-brand",
            guide=_guide(),
            drive_inbox_folder_id="inbox",
            drive_processed_folder_id="processed",
            timezone="Not/AZone",
        )

    update = BrandUpdateRequest(daily_run_time=None)
    assert "daily_run_time" in update.model_fields_set
    assert update.daily_run_time is None


def test_default_brand_automation_mode_maps_legacy_env() -> None:
    assert default_brand_automation_mode("postiz_draft") == "postiz_draft"
    assert default_brand_automation_mode("sidecar") == "approval_required"


def test_captioning_can_transition_to_approved() -> None:
    assert can_transition(AssetStatus.CAPTIONING, AssetStatus.APPROVED)
    assert assert_transition(AssetStatus.CAPTIONING, AssetStatus.APPROVED) == AssetStatus.APPROVED


def test_brand_should_run_ingest_daily_window_and_idempotency() -> None:
    brand = Brand(
        name="Savanna",
        slug="savanna",
        guide={"voice": "warm"},
        drive_inbox_folder_id="in",
        drive_processed_folder_id="out",
        automation_mode="approval_required",
        daily_run_time="08:00",
        timezone="Africa/Nairobi",
        last_run_at=None,
    )
    # 07:59 Nairobi -> too early
    early = datetime(2026, 12, 2, 4, 59, tzinfo=UTC)  # 07:59 EAT
    assert brand_should_run_ingest(brand, now_utc=early) is False

    # 08:00 Nairobi -> due
    due = datetime(2026, 12, 2, 5, 0, tzinfo=UTC)  # 08:00 EAT
    assert brand_should_run_ingest(brand, now_utc=due) is True

    # Already ran today in brand TZ
    brand.last_run_at = due
    assert brand_should_run_ingest(brand, now_utc=due + timedelta(hours=2)) is False

    # Force always
    assert brand_should_run_ingest(brand, now_utc=due, force=True) is True

    # Continuous poll when daily_run_time is None
    brand.daily_run_time = None
    brand.last_run_at = due
    assert brand_should_run_ingest(brand, now_utc=due) is True


def test_reconcile_and_parse_suggested_post_time() -> None:
    now = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    suggested = now + timedelta(hours=2)
    find_slot = now + timedelta(hours=5)
    chosen, source = reconcile_suggested_with_slot(
        suggested=suggested,
        find_slot=find_slot,
        now_utc=now,
    )
    assert chosen == find_slot
    assert source == "find_slot_after_suggestion"

    parsed = parse_suggested_post_time("2026-12-03T09:00:00Z")
    assert parsed is not None
    assert parsed == datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    assert parse_suggested_post_time("not-a-date") is None


@pytest.mark.asyncio
async def test_resolve_schedule_prefers_filename_intent() -> None:
    brand = Brand(
        name="Savanna",
        slug="savanna",
        guide={"voice": "warm"},
        drive_inbox_folder_id="in",
        drive_processed_folder_id="out",
        automation_mode="auto_schedule",
        timezone="UTC",
        use_channel_timeslots=False,
    )
    future_day = (datetime.now(UTC) + timedelta(days=3)).date().isoformat()
    intent = AssetIntent(target_date=future_day)
    postiz = AsyncMock()
    postiz.find_slot = AsyncMock(
        return_value=datetime.now(UTC) + timedelta(days=10),
    )
    postiz.get_integration_timeslots = AsyncMock(return_value=[])
    channel = BrandChannel(
        brand_id=brand.id,
        platform="facebook",
        postiz_integration_id="fb-1",
        is_active=True,
    )
    result = await resolve_schedule_datetime(
        brand=brand,
        intent=intent,
        suggested_post_time=None,
        postiz=postiz,
        channels=[channel],
    )
    assert result.source in {"filename_intent", "filename_intent_reconciled_find_slot"}
    assert result.chosen > datetime.now(UTC)
    postiz.find_slot.assert_awaited()


@pytest.mark.asyncio
async def test_resolve_schedule_uses_channel_timeslots_when_enabled() -> None:
    slot = datetime.now(UTC) + timedelta(hours=6)
    earlier_ai = datetime.now(UTC) + timedelta(hours=2)
    brand = Brand(
        name="Savanna",
        slug="savanna",
        guide={"voice": "warm"},
        drive_inbox_folder_id="in",
        drive_processed_folder_id="out",
        automation_mode="auto_schedule",
        timezone="UTC",
        use_channel_timeslots=True,
    )
    postiz = AsyncMock()
    postiz.find_slot = AsyncMock(return_value=slot)
    postiz.get_integration_timeslots = AsyncMock(
        return_value=[type("T", (), {"time": 120})()]
    )
    channel = BrandChannel(
        brand_id=brand.id,
        platform="bluesky",
        postiz_integration_id="bsky-1",
        is_active=True,
    )
    result = await resolve_schedule_datetime(
        brand=brand,
        intent=AssetIntent(),
        suggested_post_time=earlier_ai.isoformat().replace("+00:00", "Z"),
        postiz=postiz,
        channels=[channel],
    )
    assert result.source == "channel_timeslot"
    assert result.chosen == slot
    assert result.find_slot == slot
    postiz.find_slot.assert_awaited_once()
    postiz.get_integration_timeslots.assert_awaited_once_with("bsky-1")


@pytest.mark.asyncio
async def test_resolve_schedule_hybrid_when_channel_timeslots_disabled() -> None:
    slot = datetime.now(UTC) + timedelta(hours=6)
    ai_suggestion = datetime.now(UTC) + timedelta(hours=2)
    brand = Brand(
        name="Savanna",
        slug="savanna",
        guide={"voice": "warm"},
        drive_inbox_folder_id="in",
        drive_processed_folder_id="out",
        automation_mode="auto_schedule",
        timezone="UTC",
        use_channel_timeslots=False,
    )
    postiz = AsyncMock()
    postiz.find_slot = AsyncMock(return_value=slot)
    postiz.get_integration_timeslots = AsyncMock(return_value=[])
    channel = BrandChannel(
        brand_id=brand.id,
        platform="bluesky",
        postiz_integration_id="bsky-1",
        is_active=True,
    )
    result = await resolve_schedule_datetime(
        brand=brand,
        intent=AssetIntent(),
        suggested_post_time=ai_suggestion.isoformat().replace("+00:00", "Z"),
        postiz=postiz,
        channels=[channel],
    )
    # Hybrid reconcile prefers later of AI vs find-slot → find_slot wins here
    assert result.source == "find_slot_after_suggestion"
    assert result.chosen == slot


def test_brand_schema_accepts_use_channel_timeslots() -> None:
    created = BrandCreateRequest(
        name="Savanna Craft",
        slug="savanna-craft",
        guide=_guide(),
        drive_inbox_folder_id="inbox",
        drive_processed_folder_id="processed",
        use_channel_timeslots=False,
    )
    assert created.use_channel_timeslots is False
    updated = BrandUpdateRequest(use_channel_timeslots=True)
    assert updated.use_channel_timeslots is True


def test_brand_schema_accepts_max_media_bytes() -> None:
    created = BrandCreateRequest(
        name="Savanna Craft",
        slug="savanna-craft",
        guide=_guide(),
        drive_inbox_folder_id="inbox",
        drive_processed_folder_id="processed",
        max_media_bytes=50 * 1024 * 1024,
    )
    assert created.max_media_bytes == 50 * 1024 * 1024
    cleared = BrandUpdateRequest(max_media_bytes=None)
    assert "max_media_bytes" in cleared.model_fields_set
    assert cleared.max_media_bytes is None
    with pytest.raises(ValidationError):
        BrandUpdateRequest(max_media_bytes=100)


@pytest.mark.asyncio
@respx.mock
async def test_postiz_client_notify_pending_approval() -> None:
    base = "http://postiz.test/api/public/v1"
    client = PostizClient(base_url=base, api_key="raw-key", create_post_max_per_hour=10)
    route = respx.post(f"{base}/sidecar/pending-approval").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    await client.notify_pending_approval(
        brand_id="brand-1",
        asset_id="asset-1",
        filename="promo.jpg",
    )
    assert route.called
    assert route.calls.last.request.headers["Authorization"] == "raw-key"
    body = route.calls.last.request.read()
    assert json.loads(body) == {
        "brand_id": "brand-1",
        "asset_id": "asset-1",
        "filename": "promo.jpg",
    }
    await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_postiz_client_find_slot() -> None:
    base = "http://postiz.test/api/public/v1"
    client = PostizClient(base_url=base, api_key="raw-key", create_post_max_per_hour=10)
    respx.get(f"{base}/find-slot/int-123").mock(
        return_value=httpx.Response(200, json={"date": "2026-12-05T14:30:00.000Z"})
    )
    slot = await client.find_slot("int-123")
    assert slot == datetime(2026, 12, 5, 14, 30, tzinfo=UTC)

    respx.get(f"{base}/find-slot/bad").mock(
        return_value=httpx.Response(200, json={"oops": True})
    )
    with pytest.raises(PostizPermanentError):
        await client.find_slot("bad")
    await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_postiz_client_get_integration_timeslots() -> None:
    base = "http://postiz.test/api/public/v1"
    client = PostizClient(base_url=base, api_key="raw-key", create_post_max_per_hour=10)
    respx.get(f"{base}/integrations").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": "bsky-1",
                    "name": "Brand",
                    "identifier": "bluesky",
                    "postingTimes": [{"time": 120}, {"time": 400}],
                }
            ],
        )
    )
    slots = await client.get_integration_timeslots("bsky-1")
    assert [s.time for s in slots] == [120, 400]

    with pytest.raises(PostizPermanentError, match="not found"):
        await client.get_integration_timeslots("missing")
    await client.aclose()


def test_nairobi_day_boundary_does_not_double_fire() -> None:
    """last_run_at near UTC midnight must still count as same Nairobi calendar day."""
    brand = Brand(
        name="Savanna",
        slug="savanna",
        guide={"voice": "warm"},
        drive_inbox_folder_id="in",
        drive_processed_folder_id="out",
        daily_run_time="08:00",
        timezone="Africa/Nairobi",
        # 23:30 UTC on Dec 1 = 02:30 EAT Dec 2
        last_run_at=datetime(2026, 12, 1, 23, 30, tzinfo=UTC),
    )
    # 08:05 EAT Dec 2 = 05:05 UTC Dec 2 — same Nairobi day as last_run
    now = datetime(2026, 12, 2, 5, 5, tzinfo=UTC)
    assert now.astimezone(ZoneInfo("Africa/Nairobi")).date() == brand.last_run_at.astimezone(
        ZoneInfo("Africa/Nairobi")
    ).date()
    assert brand_should_run_ingest(brand, now_utc=now) is False
