from __future__ import annotations

import re

from app.brands.schemas import BrandGuide

# Verified against FacebookProvider.maxLength() and InstagramProvider.maxLength() in postiz-app
FACEBOOK_MAX_CHARS = 63_206
INSTAGRAM_MAX_CHARS = 2_200


def _contains_banned_term(text: str, term: str) -> bool:
    cleaned = term.strip()
    if not cleaned:
        return False
    # Use word boundaries when term starts/ends with word characters
    prefix = r"\b" if re.match(r"^\w", cleaned) else ""
    suffix = r"\b" if re.search(r"\w$", cleaned) else ""
    pattern = re.compile(f"{prefix}{re.escape(cleaned)}{suffix}", re.IGNORECASE)
    return pattern.search(text) is not None


def _contains_hashtag(text: str, hashtag: str) -> bool:
    normalized = hashtag.strip()
    if not normalized.startswith("#"):
        normalized = f"#{normalized}"
    # Ensure exact hashtag token match (not a prefix of a longer hashtag)
    pattern = re.compile(rf"(?<!\w){re.escape(normalized)}(?!\w)", re.IGNORECASE)
    return pattern.search(text) is not None


def validate_single_platform_caption(
    *,
    platform: str,
    text: str,
    max_chars: int,
    guide: BrandGuide,
) -> list[str]:
    errors: list[str] = []
    stripped = text.strip()
    if not stripped:
        errors.append(f"{platform}: caption must not be empty")
        return errors

    if len(stripped) > max_chars:
        errors.append(
            f"{platform}: caption length ({len(stripped)}) exceeds max {max_chars} characters"
        )

    for banned in guide.banned_words:
        if _contains_banned_term(stripped, banned):
            errors.append(f"{platform}: caption contains banned word '{banned}'")

    for required_tag in guide.hashtags.always:
        if not _contains_hashtag(stripped, required_tag):
            errors.append(f"{platform}: caption is missing required hashtag '{required_tag}'")

    return errors


def validate_caption_pair(
    *,
    caption_facebook: str,
    caption_instagram: str,
    guide: BrandGuide,
) -> list[str]:
    """
    Deterministic post-generation caption checks per Spec §7.2:
    non-empty, platform length limits, no banned words, required hashtags present.
    """
    violations: list[str] = []
    violations.extend(
        validate_single_platform_caption(
            platform="facebook",
            text=caption_facebook,
            max_chars=FACEBOOK_MAX_CHARS,
            guide=guide,
        )
    )
    violations.extend(
        validate_single_platform_caption(
            platform="instagram",
            text=caption_instagram,
            max_chars=INSTAGRAM_MAX_CHARS,
            guide=guide,
        )
    )
    return violations
