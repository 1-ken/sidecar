from __future__ import annotations

import mimetypes
import tempfile
import uuid
from pathlib import Path
from typing import Literal

from fastapi import UploadFile, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.intent import AssetIntent, sanitize_filename
from app.assets.state import MediaType
from app.assets.validation import validate_caption_pair
from app.brands.models import Brand
from app.brands.schemas import BrandGuide, HashtagRules
from app.core.config import Settings
from app.core.errors import (
    AppError,
    NotFoundError,
    UpstreamIntegrationError,
    UpstreamUnavailableError,
    ValidationDomainError,
)
from app.integrations.ai import (
    AIIntegrationError,
    AITransientError,
    CaptionWriter,
    MediaAnalyzer,
)
from app.integrations.drive import ALLOWED_MEDIA_MIMES, classify_media_type
from app.playground.schemas import PlaygroundGenerateResponse
from app.worker.jobs.process import MAX_CAPTION_VALIDATION_ATTEMPTS

_UPLOAD_CHUNK_BYTES = 1024 * 1024  # 1 MiB
_DEFAULT_PLAYGROUND_VOICE = "friendly, engaging, concise social media voice"

_EXT_MIME_FALLBACKS: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
}


def _split_csv(raw: str | None) -> list[str]:
    if raw is None:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _clean_optional_str(raw: str | None) -> str | None:
    if raw is None:
        return None
    stripped = raw.strip()
    return stripped if stripped else None


def resolve_upload_mime_and_type(
    filename: str,
    content_type: str | None,
) -> tuple[str, Literal["image", "video"]]:
    candidate = (content_type or "").split(";")[0].strip().lower()
    if candidate not in ALLOWED_MEDIA_MIMES:
        ext = Path(filename).suffix.lower()
        guessed, _ = mimetypes.guess_type(filename)
        candidate = _EXT_MIME_FALLBACKS.get(ext) or (guessed or "").lower()

    classified = classify_media_type(candidate)
    if classified is None:
        allowed_str = ", ".join(sorted(ALLOWED_MEDIA_MIMES))
        raise ValidationDomainError(
            f"Unsupported media type '{content_type or candidate or 'unknown'}'. Allowed: {allowed_str}",
            details={"allowed_mime_types": sorted(ALLOWED_MEDIA_MIMES)},
        )

    media_kind: Literal["image", "video"] = "video" if classified == MediaType.VIDEO else "image"
    return candidate, media_kind


async def _stream_upload_to_path(
    upload: UploadFile,
    destination: Path,
    *,
    max_bytes: int,
) -> int:
    total = 0
    with destination.open("wb") as out_file:
        while True:
            chunk = await upload.read(_UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise AppError(
                    f"Uploaded file exceeds maximum size of {max_bytes} bytes",
                    code="PAYLOAD_TOO_LARGE",
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    details={"max_media_bytes": max_bytes},
                )
            out_file.write(chunk)

    if total == 0:
        raise ValidationDomainError("Uploaded file must not be empty")
    return total


async def resolve_playground_brand_guide(
    session: AsyncSession,
    *,
    brand_id_raw: str | None,
    voice: str | None,
    hashtags_always: str | None,
    hashtags_pool: str | None,
    banned_words: str | None,
    emoji_rules: str | None,
    cta: str | None,
) -> BrandGuide:
    cleaned_brand_id = _clean_optional_str(brand_id_raw)
    if cleaned_brand_id is not None:
        try:
            parsed_id = uuid.UUID(cleaned_brand_id)
        except ValueError as exc:
            raise ValidationDomainError(f"Invalid brand_id UUID '{cleaned_brand_id}'") from exc
        brand = (
            await session.execute(select(Brand).where(Brand.id == parsed_id))
        ).scalar_one_or_none()
        if brand is None:
            raise NotFoundError(f"Brand '{parsed_id}' not found")
        base_guide = BrandGuide.model_validate(brand.guide)
    else:
        base_guide = BrandGuide(voice=_DEFAULT_PLAYGROUND_VOICE)

    effective_voice = _clean_optional_str(voice) or base_guide.voice
    effective_always = (
        _split_csv(hashtags_always)
        if _clean_optional_str(hashtags_always) is not None
        else list(base_guide.hashtags.always)
    )
    effective_pool = (
        _split_csv(hashtags_pool)
        if _clean_optional_str(hashtags_pool) is not None
        else list(base_guide.hashtags.pool)
    )
    effective_banned = (
        _split_csv(banned_words)
        if _clean_optional_str(banned_words) is not None
        else list(base_guide.banned_words)
    )
    effective_emoji = (
        _clean_optional_str(emoji_rules)
        if _clean_optional_str(emoji_rules) is not None
        else base_guide.emoji_rules
    )
    cleaned_cta = _clean_optional_str(cta)
    effective_ctas = [cleaned_cta] if cleaned_cta is not None else list(base_guide.cta_patterns)

    try:
        return BrandGuide(
            voice=effective_voice,
            banned_words=effective_banned,
            hashtags=HashtagRules(always=effective_always, pool=effective_pool),
            emoji_rules=effective_emoji or "",
            cta_patterns=effective_ctas,
            examples=list(base_guide.examples),
        )
    except ValidationError as exc:
        raise ValidationDomainError(
            "Invalid brand guide parameters",
            details={"issues": exc.errors()},
        ) from exc


async def run_playground_generation(
    session: AsyncSession,
    *,
    upload: UploadFile,
    analyzer: MediaAnalyzer,
    caption_writer: CaptionWriter,
    settings: Settings,
    brand_id_raw: str | None = None,
    voice: str | None = None,
    hashtags_always: str | None = None,
    hashtags_pool: str | None = None,
    banned_words: str | None = None,
    emoji_rules: str | None = None,
    campaign: str | None = None,
    cta: str | None = None,
) -> PlaygroundGenerateResponse:
    safe_filename = sanitize_filename(upload.filename or "uploaded_media")
    mime_type, media_kind = resolve_upload_mime_and_type(safe_filename, upload.content_type)
    guide = await resolve_playground_brand_guide(
        session,
        brand_id_raw=brand_id_raw,
        voice=voice,
        hashtags_always=hashtags_always,
        hashtags_pool=hashtags_pool,
        banned_words=banned_words,
        emoji_rules=emoji_rules,
        cta=cta,
    )
    intent = AssetIntent(
        campaign=_clean_optional_str(campaign),
        cta=_clean_optional_str(cta),
    )

    suffix = Path(safe_filename).suffix or (".mp4" if media_kind == "video" else ".jpg")
    with tempfile.TemporaryDirectory(prefix="sidecar_playground_") as tmp_dir:
        local_path = Path(tmp_dir) / f"upload{suffix}"
        await _stream_upload_to_path(
            upload,
            local_path,
            max_bytes=settings.max_media_bytes,
        )
        try:
            analysis_res = await analyzer.analyze(
                local_path,
                mime_type=mime_type,
                media_type=media_kind,
            )
        except AITransientError as exc:
            raise UpstreamUnavailableError(
                f"Media analysis temporarily unavailable: {exc}",
                details={"provider": analyzer.provider_name},
            ) from exc
        except AIIntegrationError as exc:
            raise UpstreamIntegrationError(
                f"Media analysis failed: {exc}",
                details={"provider": analyzer.provider_name},
            ) from exc

    violations: list[str] | None = None
    total_caption_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }

    for attempt in range(1, MAX_CAPTION_VALIDATION_ATTEMPTS + 1):
        try:
            gen_res = await caption_writer.generate_captions(
                analysis=analysis_res.summary,
                guide=guide,
                intent=intent,
                violation_feedback=violations,
            )
        except AITransientError as exc:
            raise UpstreamUnavailableError(
                f"Caption generation temporarily unavailable: {exc}",
                details={"provider": caption_writer.provider_name},
            ) from exc
        except AIIntegrationError as exc:
            raise UpstreamIntegrationError(
                f"Caption generation failed: {exc}",
                details={"provider": caption_writer.provider_name},
            ) from exc

        for k, v in gen_res.usage.to_dict().items():
            total_caption_usage[k] = total_caption_usage.get(k, 0) + v

        current_violations = validate_caption_pair(
            caption_facebook=gen_res.captions.caption_facebook,
            caption_instagram=gen_res.captions.caption_instagram,
            guide=guide,
            caption_bluesky=gen_res.captions.caption_bluesky,
            require_bluesky=True,
        )
        if not current_violations:
            return PlaygroundGenerateResponse(
                filename=safe_filename,
                mime_type=mime_type,
                media_type=media_kind,
                analyzer_provider=analyzer.provider_name,
                caption_provider=caption_writer.provider_name,
                analysis=analysis_res.summary,
                caption_facebook=gen_res.captions.caption_facebook.strip(),
                caption_instagram=gen_res.captions.caption_instagram.strip(),
                caption_bluesky=gen_res.captions.caption_bluesky.strip(),
                attempts=attempt,
                guide_used=guide,
                analysis_usage=analysis_res.usage.to_dict(),
                caption_usage=total_caption_usage,
            )
        violations = current_violations

    raise ValidationDomainError(
        f"Generated captions did not pass brand checks after {MAX_CAPTION_VALIDATION_ATTEMPTS} attempts",
        details={"violations": violations or []},
    )
