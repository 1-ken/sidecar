from __future__ import annotations

from app.assets.intent import parse_filename_intent, sanitize_filename
from app.assets.state import MediaType
from app.integrations.drive import classify_media_type


def test_parse_filename_intent_structured_and_unstructured() -> None:
    name, intent = parse_filename_intent("festive_launch__DM us to order__2026-12-15__tote_bag.jpg")
    assert name == "festive_launch__DM us to order__2026-12-15__tote_bag.jpg"
    assert intent.campaign == "festive_launch"
    assert intent.cta == "DM us to order"
    assert intent.target_date == "2026-12-15"

    # Unstructured filename gracefully produces empty intent
    plain_name, plain_intent = parse_filename_intent("IMG_9021.JPG")
    assert plain_name == "IMG_9021.JPG"
    assert plain_intent.campaign is None
    assert plain_intent.cta is None
    assert plain_intent.target_date is None

    # Invalid ISO date falls back to empty intent
    _bad_name, bad_intent = parse_filename_intent("camp__cta__2026-99-99__photo.png")
    assert bad_intent.campaign is None
    assert bad_intent.target_date is None


def test_sanitize_filename_blocks_traversal_and_classify_mime() -> None:
    cleaned = sanitize_filename('../../etc/passwd/../../../sneaker<>:"|?*.jpeg')
    assert "/" not in cleaned
    assert ".." not in cleaned
    assert cleaned.endswith(".jpeg")

    assert classify_media_type("image/jpeg") == MediaType.IMAGE
    assert classify_media_type("video/mp4") == MediaType.VIDEO
    assert classify_media_type("application/pdf") is None
