from __future__ import annotations

import re

from app.brands.schemas import BrandGuide

# Verified against FacebookProvider.maxLength() and InstagramProvider.maxLength() in postiz-app.
# Bluesky ~300 graphemes; use 300 chars as a safe sidecar guardrail.
FACEBOOK_MAX_CHARS = 63_206
INSTAGRAM_MAX_CHARS = 2_200
BLUESKY_MAX_CHARS = 300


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


_PLATFORM_MAX_CHARS: dict[str, int] = {
    "facebook": FACEBOOK_MAX_CHARS,
    "instagram": INSTAGRAM_MAX_CHARS,
    "bluesky": BLUESKY_MAX_CHARS,
}


def validate_captions_for_platforms(
    *,
    captions: dict[str, str],
    platforms: set[str] | frozenset[str],
    guide: BrandGuide,
) -> list[str]:
    """Validate captions only for the platforms the brand actually posts to."""
    violations: list[str] = []
    for platform in sorted(platforms):
        max_chars = _PLATFORM_MAX_CHARS.get(platform)
        if max_chars is None:
            violations.append(f"{platform}: unsupported platform for caption validation")
            continue
        violations.extend(
            validate_single_platform_caption(
                platform=platform,
                text=captions.get(platform, ""),
                max_chars=max_chars,
                guide=guide,
            )
        )
    return violations


def validate_caption_pair(
    *,
    caption_facebook: str,
    caption_instagram: str,
    guide: BrandGuide,
    caption_bluesky: str | None = None,
    require_bluesky: bool = False,
) -> list[str]:
    """
    Deterministic post-generation caption checks per Spec §7.2:
    non-empty, platform length limits, no banned words, required hashtags present.
    """
    platforms: set[str] = {"facebook", "instagram"}
    captions = {
        "facebook": caption_facebook,
        "instagram": caption_instagram,
    }
    if require_bluesky:
        platforms.add("bluesky")
        captions["bluesky"] = caption_bluesky or ""
    return validate_captions_for_platforms(
        captions=captions,
        platforms=platforms,
        guide=guide,
    )
