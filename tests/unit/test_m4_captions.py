from __future__ import annotations

from types import SimpleNamespace

from app.assets.state import CaptionStatus, Platform
from app.assets.validation import (
    BLUESKY_MAX_CHARS,
    INSTAGRAM_MAX_CHARS,
    validate_caption_pair,
    validate_captions_for_platforms,
)
from app.brands.schemas import BrandGuide
from app.integrations.claude import build_cached_brand_system_blocks
from app.worker.jobs.process import latest_usable_captions_for_platforms


def _sample_guide() -> BrandGuide:
    return BrandGuide(
        voice="friendly Kenyan English",
        banned_words=["cheap", "guaranteed"],
        hashtags={"always": ["#SavannaCraft"], "pool": ["#Nairobi"]},
        emoji_rules="max 2",
        cta_patterns=["DM us to order"],
        examples=[],
    )


def test_caption_validation_passes_clean_captions() -> None:
    guide = _sample_guide()
    violations = validate_caption_pair(
        caption_facebook="Timeless leather tote for daily adventures. DM us to order #SavannaCraft",
        caption_instagram="Timeless leather tote ✨ DM us to order #SavannaCraft #Nairobi",
        guide=guide,
    )
    assert violations == []


def test_caption_validation_catches_banned_words_missing_hashtags_empty_and_length() -> None:
    guide = _sample_guide()
    violations = validate_caption_pair(
        caption_facebook="Super CHEAP bag with guaranteed quality!",
        caption_instagram="x" * (INSTAGRAM_MAX_CHARS + 5),
        guide=guide,
    )
    assert any("banned word 'cheap'" in v for v in violations)
    assert any("banned word 'guaranteed'" in v for v in violations)
    assert any("missing required hashtag '#SavannaCraft'" in v for v in violations)
    assert any("instagram: caption length" in v for v in violations)

    empty_violations = validate_caption_pair(
        caption_facebook="   ",
        caption_instagram="Valid #SavannaCraft",
        guide=guide,
    )
    assert empty_violations == ["facebook: caption must not be empty"]


def test_bluesky_caption_length_and_platform_filter() -> None:
    guide = _sample_guide()
    ok = validate_captions_for_platforms(
        captions={"bluesky": "Leather tote for Nairobi days #SavannaCraft"},
        platforms={"bluesky"},
        guide=guide,
    )
    assert ok == []
    too_long = validate_captions_for_platforms(
        captions={"bluesky": "x" * (BLUESKY_MAX_CHARS + 1)},
        platforms={"bluesky"},
        guide=guide,
    )
    assert any("bluesky: caption length" in v for v in too_long)


def test_cached_system_block_marks_ephemeral_cache_control() -> None:
    guide = _sample_guide()
    blocks = build_cached_brand_system_blocks(guide)
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"
    assert blocks[0].get("cache_control") == {"type": "ephemeral"}
    assert "#SavannaCraft" in blocks[0]["text"]


def test_latest_usable_captions_skips_when_complete_drafts_exist() -> None:
    caps = [
        SimpleNamespace(
            platform=Platform.BLUESKY.value,
            text="Hello Nairobi #SavannaCraft",
            status=CaptionStatus.DRAFT.value,
            version=2,
        ),
        SimpleNamespace(
            platform=Platform.BLUESKY.value,
            text="old",
            status=CaptionStatus.FAILED.value,
            version=1,
        ),
    ]
    usable = latest_usable_captions_for_platforms(caps, {Platform.BLUESKY.value})
    assert usable is not None
    version, by_platform = usable
    assert version == 2
    assert by_platform[Platform.BLUESKY.value].text.startswith("Hello")


def test_latest_usable_captions_requires_all_active_platforms() -> None:
    caps = [
        SimpleNamespace(
            platform=Platform.BLUESKY.value,
            text="Only bluesky",
            status=CaptionStatus.DRAFT.value,
            version=1,
        ),
    ]
    assert (
        latest_usable_captions_for_platforms(
            caps, {Platform.BLUESKY.value, Platform.FACEBOOK.value}
        )
        is None
    )


def test_latest_usable_captions_rejects_failed_or_empty() -> None:
    caps = [
        SimpleNamespace(
            platform=Platform.BLUESKY.value,
            text="   ",
            status=CaptionStatus.DRAFT.value,
            version=1,
        ),
    ]
    assert latest_usable_captions_for_platforms(caps, {Platform.BLUESKY.value}) is None
    caps2 = [
        SimpleNamespace(
            platform=Platform.BLUESKY.value,
            text="ok",
            status=CaptionStatus.FAILED.value,
            version=1,
        ),
    ]
    assert latest_usable_captions_for_platforms(caps2, {Platform.BLUESKY.value}) is None
