from __future__ import annotations

import re
from datetime import date
from pathlib import PurePath

from pydantic import BaseModel

_UNSAFE_CHARS_RE = re.compile(r"[^A-Za-z0-9._\- ]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_MAX_FILENAME_LEN = 240


class AssetIntent(BaseModel):
    """Structured campaign/CTA/date metadata parsed from Drive filenames."""

    campaign: str | None = None
    cta: str | None = None
    target_date: str | None = None


def sanitize_filename(raw_filename: str) -> str:
    """Strip path traversal components, control characters, and unsafe symbols."""
    leaf = PurePath(raw_filename.replace("\\", "/")).name.strip()
    cleaned = _UNSAFE_CHARS_RE.sub("_", leaf)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        return "unnamed_media"
    if len(cleaned) <= _MAX_FILENAME_LEN:
        return cleaned

    dot_idx = cleaned.rfind(".")
    if 0 < dot_idx < len(cleaned) - 1 and (len(cleaned) - dot_idx) <= 12:
        ext = cleaned[dot_idx:]
        stem = cleaned[: _MAX_FILENAME_LEN - len(ext)]
        return f"{stem}{ext}"
    return cleaned[:_MAX_FILENAME_LEN]


def parse_filename_intent(raw_filename: str) -> tuple[str, AssetIntent]:
    """
    Parse optional intent pattern per Spec §7.1:
    `campaign__cta__YYYY-MM-DD__name.jpg` -> (sanitized_filename, AssetIntent)
    """
    sanitized = sanitize_filename(raw_filename)
    dot_idx = sanitized.rfind(".")
    stem = sanitized[:dot_idx] if dot_idx > 0 else sanitized

    parts = stem.split("__", maxsplit=3)
    if len(parts) != 4:
        return sanitized, AssetIntent()

    raw_campaign, raw_cta, raw_date, _rest = (part.strip() for part in parts)
    parsed_date: str | None = None
    if raw_date:
        try:
            parsed_date = date.fromisoformat(raw_date).isoformat()
        except ValueError:
            # Not a valid ISO date -> treat filename as unstructured
            return sanitized, AssetIntent()

    return (
        sanitized,
        AssetIntent(
            campaign=raw_campaign or None,
            cta=raw_cta or None,
            target_date=parsed_date,
        ),
    )
