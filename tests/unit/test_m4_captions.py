from __future__ import annotations

from app.assets.validation import (
    INSTAGRAM_MAX_CHARS,
    validate_caption_pair,
)
from app.brands.schemas import BrandGuide
from app.integrations.claude import build_cached_brand_system_blocks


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


def test_cached_system_block_marks_ephemeral_cache_control() -> None:
    guide = _sample_guide()
    blocks = build_cached_brand_system_blocks(guide)
    assert len(blocks) == 1
    assert blocks[0]["type"] == "text"
    assert blocks[0].get("cache_control") == {"type": "ephemeral"}
    assert "#SavannaCraft" in blocks[0]["text"]
