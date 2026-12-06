from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.brands.schemas import BrandCreateRequest, BrandGuide


def test_brand_guide_normalizes_hashtags_and_strips_banned_words() -> None:
    guide = BrandGuide(
        voice="friendly, concise, Kenyan English with light Sheng",
        banned_words=[" cheap ", "", "guaranteed"],
        hashtags={"always": ["BrandName", "#Nairobi"], "pool": ["Kenya"]},
        emoji_rules="max 2 per caption",
        cta_patterns=["DM us to order"],
        examples=[{"platform": "instagram", "caption": "Safi sana #BrandName"}],
    )
    assert guide.hashtags.always == ["#BrandName", "#Nairobi"]
    assert guide.hashtags.pool == ["#Kenya"]
    assert guide.banned_words == ["cheap", "guaranteed"]


def test_brand_create_rejects_invalid_slug_or_whitespace_hashtag() -> None:
    with pytest.raises(ValidationError):
        BrandCreateRequest(
            name="Bad Brand",
            slug="Not Valid Slug!",
            guide=BrandGuide(voice="clear and friendly"),
            drive_inbox_folder_id="inbox-1",
            drive_processed_folder_id="proc-1",
        )

    with pytest.raises(ValidationError):
        BrandGuide(
            voice="clear and friendly",
            hashtags={"always": ["#has space"], "pool": []},
        )


def test_brand_create_normalizes_drive_folder_urls() -> None:
    brand = BrandCreateRequest(
        name="Keen Solves",
        slug="keen-solves",
        guide=BrandGuide(voice="clear and friendly voice"),
        drive_inbox_folder_id=(
            "https://drive.google.com/drive/folders/"
            "11U1dV69sbiDskmo1svtgWfPGtoDe43bZ?usp=drive_link"
        ),
        drive_processed_folder_id="1ProcessedRawId",
    )
    assert brand.drive_inbox_folder_id == "11U1dV69sbiDskmo1svtgWfPGtoDe43bZ"
    assert brand.drive_processed_folder_id == "1ProcessedRawId"


def test_brand_create_rejects_placeholder_drive_folder() -> None:
    with pytest.raises(ValidationError):
        BrandCreateRequest(
            name="Bad Drive",
            slug="bad-drive",
            guide=BrandGuide(voice="clear and friendly voice"),
            drive_inbox_folder_id="replace-with-inbox-id",
            drive_processed_folder_id="proc-1",
        )
