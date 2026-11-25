from __future__ import annotations

import tempfile
import uuid
from pathlib import Path

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.assets.intent import AssetIntent
from app.assets.models import Asset, Caption, JobEvent
from app.assets.state import (
    AssetStatus,
    CaptionStatus,
    EventLevel,
    MediaType,
    Platform,
    assert_transition,
)
from app.assets.validation import validate_caption_pair
from app.brands.models import Brand
from app.brands.schemas import BrandGuide
from app.integrations.claude import ClaudeGateway, ClaudeIntegrationError
from app.integrations.drive import DriveError, DriveGateway

logger = structlog.get_logger(__name__)

# Spec §7.2: On post-generation check failure, regenerate up to 2 times (3 total attempts)
MAX_CAPTION_VALIDATION_ATTEMPTS = 3


async def claim_next_asset_for_processing(
    session_maker: async_sessionmaker[AsyncSession],
) -> tuple[uuid.UUID, AssetStatus] | None:
    """
    Claim one ingested (or captioning) asset safely across multiple workers using
    SELECT ... FOR UPDATE SKIP LOCKED (no Redis required).
    """
    async with session_maker() as session:
        stmt = (
            select(Asset)
            .where(
                Asset.status.in_(
                    [
                        AssetStatus.INGESTED.value,
                        AssetStatus.CAPTIONING.value,
                    ]
                )
            )
            .order_by(Asset.created_at.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        asset = (await session.execute(stmt)).scalar_one_or_none()
        if asset is None:
            return None

        if asset.status == AssetStatus.INGESTED.value:
            next_status = assert_transition(asset.status, AssetStatus.ANALYZING)
            asset.status = next_status.value
            asset.error = None
            await session.commit()
            return asset.id, AssetStatus.ANALYZING

        return asset.id, AssetStatus.CAPTIONING


async def generate_and_store_captions_for_asset(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    asset_id: uuid.UUID,
    claude: ClaudeGateway,
) -> bool:
    """
    Generate FB + IG captions using brand guide + prompt caching + structured output,
    enforcing deterministic guardrails with up to 2 regenerations on failure.
    Returns True if captions succeeded and transitioned to pending_approval.
    """
    async with session_maker() as session:
        stmt = select(Asset).where(Asset.id == asset_id).with_for_update(skip_locked=True)
        asset = (await session.execute(stmt)).scalar_one_or_none()
        if asset is None or asset.status != AssetStatus.CAPTIONING.value:
            return False
        if not asset.analysis:
            asset.status = assert_transition(asset.status, AssetStatus.FAILED).value
            asset.error = "Cannot generate captions without completed media analysis"
            await session.commit()
            return False

        brand = (
            await session.execute(select(Brand).where(Brand.id == asset.brand_id))
        ).scalar_one()
        max_ver_raw = (
            await session.execute(
                select(func.max(Caption.version)).where(Caption.asset_id == asset.id)
            )
        ).scalar_one_or_none()
        next_version = int(max_ver_raw or 0) + 1
        analysis_text = asset.analysis
        filename = asset.filename
        guide = BrandGuide.model_validate(brand.guide)
        intent = AssetIntent.model_validate(asset.intent or {})

    violations: list[str] | None = None
    try:
        for attempt in range(1, MAX_CAPTION_VALIDATION_ATTEMPTS + 1):
            gen_result = await claude.generate_captions(
                analysis=analysis_text,
                guide=guide,
                intent=intent,
                violation_feedback=violations,
            )

            async with session_maker() as session:
                session.add(
                    JobEvent(
                        kind="claude.caption_usage",
                        ref_id=asset_id,
                        level=EventLevel.INFO.value,
                        message=f"Claude caption call (attempt {attempt}) for '{filename}'",
                        payload={
                            "attempt": attempt,
                            "version": next_version,
                            "usage": gen_result.usage.to_dict(),
                        },
                    )
                )
                await session.commit()

            current_violations = validate_caption_pair(
                caption_facebook=gen_result.captions.caption_facebook,
                caption_instagram=gen_result.captions.caption_instagram,
                guide=guide,
            )
            if not current_violations:
                async with session_maker() as session:
                    db_asset = (
                        await session.execute(select(Asset).where(Asset.id == asset_id))
                    ).scalar_one()
                    if db_asset.status != AssetStatus.CAPTIONING.value:
                        return False

                    fb_caption = Caption(
                        asset_id=db_asset.id,
                        platform=Platform.FACEBOOK.value,
                        text=gen_result.captions.caption_facebook.strip(),
                        version=next_version,
                        status=CaptionStatus.DRAFT.value,
                        attempts=attempt,
                    )
                    ig_caption = Caption(
                        asset_id=db_asset.id,
                        platform=Platform.INSTAGRAM.value,
                        text=gen_result.captions.caption_instagram.strip(),
                        version=next_version,
                        status=CaptionStatus.DRAFT.value,
                        attempts=attempt,
                    )
                    session.add_all([fb_caption, ig_caption])
                    db_asset.status = assert_transition(
                        db_asset.status,
                        AssetStatus.PENDING_APPROVAL,
                    ).value
                    db_asset.error = None
                    session.add(
                        JobEvent(
                            kind="caption.generated",
                            ref_id=db_asset.id,
                            level=EventLevel.INFO.value,
                            message=f"Generated validated FB & IG captions (v{next_version}) for '{db_asset.filename}'",
                            payload={
                                "version": next_version,
                                "attempts": attempt,
                            },
                        )
                    )
                    await session.commit()
                return True

            violations = current_violations
            async with session_maker() as session:
                session.add(
                    JobEvent(
                        kind="caption.validation_failed",
                        ref_id=asset_id,
                        level=EventLevel.WARNING.value,
                        message=f"Caption validation failed on attempt {attempt}",
                        payload={"attempt": attempt, "violations": current_violations},
                    )
                )
                await session.commit()

        # Exhausted initial + 2 regenerations
        joined_errors = "; ".join(violations or ["Unknown caption validation failure"])
        async with session_maker() as session:
            db_asset = (
                await session.execute(select(Asset).where(Asset.id == asset_id))
            ).scalar_one()
            db_asset.status = assert_transition(db_asset.status, AssetStatus.FAILED).value
            db_asset.error = f"Caption validation failed after {MAX_CAPTION_VALIDATION_ATTEMPTS} attempts: {joined_errors}"
            session.add(
                JobEvent(
                    kind="asset.failed",
                    ref_id=db_asset.id,
                    level=EventLevel.ERROR.value,
                    message=db_asset.error,
                    payload={"stage": "captioning", "violations": violations or []},
                )
            )
            await session.commit()
        return False

    except (ClaudeIntegrationError, Exception) as exc:
        await logger.aerror(
            "asset_captioning_failed",
            asset_id=str(asset_id),
            error=str(exc),
        )
        async with session_maker() as session:
            db_asset = (
                await session.execute(select(Asset).where(Asset.id == asset_id))
            ).scalar_one()
            if db_asset.status != AssetStatus.FAILED.value:
                db_asset.status = assert_transition(db_asset.status, AssetStatus.FAILED).value
            db_asset.error = str(exc)
            session.add(
                JobEvent(
                    kind="asset.failed",
                    ref_id=db_asset.id,
                    level=EventLevel.ERROR.value,
                    message=f"Asset captioning failed: {exc}",
                    payload={"stage": "captioning"},
                )
            )
            await session.commit()
        return False


async def process_claimed_asset(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    asset_id: uuid.UUID,
    claimed_stage: AssetStatus,
    drive: DriveGateway,
    claude: ClaudeGateway,
) -> None:
    """Run analysis + Drive move (if needed) followed by brand caption generation."""
    if claimed_stage == AssetStatus.ANALYZING:
        async with session_maker() as session:
            asset = (await session.execute(select(Asset).where(Asset.id == asset_id))).scalar_one()
            brand = (
                await session.execute(select(Brand).where(Brand.id == asset.brand_id))
            ).scalar_one()

        try:
            with tempfile.TemporaryDirectory(prefix="sidecar_media_") as tmp_dir:
                suffix = Path(asset.filename).suffix or ".bin"
                local_media_path = Path(tmp_dir) / f"source{suffix}"

                if not asset.analysis:
                    await drive.download_to_path(asset.drive_file_id, local_media_path)

                    if asset.media_type == MediaType.VIDEO.value:
                        raise ClaudeIntegrationError(
                            "Video frame extraction will be enabled in Milestone 7"
                        )

                    result = await claude.analyze_media(
                        [local_media_path],
                        mime_type=asset.mime_type,
                        is_video_frames=False,
                    )

                    async with session_maker() as session:
                        db_asset = (
                            await session.execute(select(Asset).where(Asset.id == asset_id))
                        ).scalar_one()
                        db_asset.analysis = result.summary
                        session.add(
                            JobEvent(
                                kind="asset.analyzed",
                                ref_id=db_asset.id,
                                level=EventLevel.INFO.value,
                                message=f"Completed Claude vision analysis for '{db_asset.filename}'",
                                payload={"usage": result.usage.to_dict()},
                            )
                        )
                        await session.commit()

                await drive.move_file(
                    asset.drive_file_id,
                    from_folder_id=brand.drive_inbox_folder_id,
                    to_folder_id=brand.drive_processed_folder_id,
                )

                async with session_maker() as session:
                    db_asset = (
                        await session.execute(select(Asset).where(Asset.id == asset_id))
                    ).scalar_one()
                    if db_asset.status == AssetStatus.ANALYZING.value:
                        db_asset.status = assert_transition(
                            db_asset.status,
                            AssetStatus.CAPTIONING,
                        ).value
                    session.add(
                        JobEvent(
                            kind="drive.moved_to_processed",
                            ref_id=db_asset.id,
                            level=EventLevel.INFO.value,
                            message=f"Moved '{db_asset.filename}' to Drive Processed folder",
                            payload={
                                "drive_file_id": db_asset.drive_file_id,
                                "processed_folder_id": brand.drive_processed_folder_id,
                            },
                        )
                    )
                    await session.commit()

        except (DriveError, ClaudeIntegrationError, Exception) as exc:
            await logger.aerror(
                "asset_analysis_failed",
                asset_id=str(asset_id),
                error=str(exc),
            )
            async with session_maker() as session:
                db_asset = (
                    await session.execute(select(Asset).where(Asset.id == asset_id))
                ).scalar_one()
                db_asset.status = assert_transition(db_asset.status, AssetStatus.FAILED).value
                db_asset.error = str(exc)
                session.add(
                    JobEvent(
                        kind="asset.failed",
                        ref_id=db_asset.id,
                        level=EventLevel.ERROR.value,
                        message=f"Asset processing failed during analysis: {exc}",
                        payload={"stage": "analyzing"},
                    )
                )
                await session.commit()
            return

    await generate_and_store_captions_for_asset(
        session_maker,
        asset_id=asset_id,
        claude=claude,
    )


async def run_process_cycle(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    drive: DriveGateway,
    claude: ClaudeGateway,
    max_items: int = 10,
) -> int:
    """Claim and process up to max_items ingested or captioning assets."""
    processed = 0
    for _ in range(max_items):
        claimed = await claim_next_asset_for_processing(session_maker)
        if claimed is None:
            break
        claimed_id, claimed_stage = claimed
        await process_claimed_asset(
            session_maker,
            asset_id=claimed_id,
            claimed_stage=claimed_stage,
            drive=drive,
            claude=claude,
        )
        processed += 1
    return processed
