from __future__ import annotations

import httpx
import pytest
import respx

from app.assets.state import Platform
from app.assets.validation import BLUESKY_MAX_CHARS, validate_captions_for_platforms
from app.brands.schemas import BrandChannelInput, BrandChannelsUpdateRequest, BrandGuide
from app.integrations.postiz import BlueskySettings, PostizClient, PostizIntegrationItem


def test_platform_enum_includes_bluesky() -> None:
    assert Platform.BLUESKY.value == "bluesky"


def test_postiz_mapped_platform_bluesky() -> None:
    item = PostizIntegrationItem(id="b1", name="My Bsky", identifier="bluesky")
    assert item.mapped_platform == "bluesky"
    unknown = PostizIntegrationItem(id="x1", name="X", identifier="x")
    assert unknown.mapped_platform is None


def test_bluesky_settings_serialize_type() -> None:
    payload = BlueskySettings().model_dump(by_alias=True, exclude_none=True)
    assert payload == {"__type": "bluesky"}


def test_brand_channels_accept_bluesky_only() -> None:
    req = BrandChannelsUpdateRequest(
        channels=[
            BrandChannelInput(platform=Platform.BLUESKY, postiz_integration_id="int-bsky-1"),
        ]
    )
    assert req.channels[0].platform == Platform.BLUESKY
    with_three = BrandChannelsUpdateRequest(
        channels=[
            BrandChannelInput(platform=Platform.FACEBOOK, postiz_integration_id="fb"),
            BrandChannelInput(platform=Platform.INSTAGRAM, postiz_integration_id="ig"),
            BrandChannelInput(platform=Platform.BLUESKY, postiz_integration_id="bsky"),
        ]
    )
    assert len(with_three.channels) == 3


def test_bluesky_validation_max_chars() -> None:
    guide = BrandGuide(
        voice="clear and friendly for Nairobi shoppers",
        banned_words=[],
        hashtags={"always": ["#SavannaCraft"], "pool": []},
    )
    assert (
        validate_captions_for_platforms(
            captions={"bluesky": "Hello Nairobi #SavannaCraft"},
            platforms={"bluesky"},
            guide=guide,
        )
        == []
    )
    violations = validate_captions_for_platforms(
        captions={"bluesky": "y" * (BLUESKY_MAX_CHARS + 5)},
        platforms={"bluesky"},
        guide=guide,
    )
    assert any("bluesky: caption length" in v for v in violations)


@pytest.mark.asyncio
@respx.mock
async def test_create_single_platform_post_accepts_bluesky_settings() -> None:
    base = "http://postiz.test/api/public/v1"
    client = PostizClient(base_url=base, api_key="raw-key", create_post_max_per_hour=10)
    route = respx.post(f"{base}/posts").mock(
        return_value=httpx.Response(
            200,
            json=[{"postId": "p-bsky-1", "integration": "int-1"}],
        )
    )
    post_id = await client.create_single_platform_post(
        post_type="schedule",
        target_date=__import__("datetime").datetime(2026, 12, 5, 10, 0, tzinfo=__import__("datetime").UTC),
        integration_id="int-1",
        content="Hello from sidecar #SavannaCraft",
        media=[],
        settings=BlueskySettings(),
    )
    assert post_id == "p-bsky-1"
    assert route.called
    body = route.calls.last.request.read()
    assert b'"__type":"bluesky"' in body or b'"__type": "bluesky"' in body
    await client.aclose()
