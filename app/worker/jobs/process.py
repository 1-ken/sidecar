from __future__ import annotations

import tempfile
import uuid
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.assets.models import Asset, JobEvent
from app.assets.state import AssetStatus, EventLevel, MediaType, assert_transition
from app.brands.models import Brand
from app.integrations.claude import ClaudeIntegrationError, VisionAnalyzerGateway
from app.integrations.drive import DriveError, DriveGateway

logger = structlog.get_logger(__name__)


async def claim_next_asset_for_processing(
    session_maker: async_sessionmaker[AsyncSession],
) -> uuid.UUID | None:
    """
    Claim one ingested asset safely across multiple workers using
    SELECT ... FOR UPDATE SKIP LOCKED (no Redis required).
    """
    async with session_maker() as session:
        stmt = (
            select(Asset)
            .where(Asset.status == AssetStatus.INGESTED.value)
            .order_by(Asset.created_at.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        asset = (await session.execute(stmt)).scalar_one_or_none()
        if asset is None:
            return None

        next_status = assert_transition(asset.status, AssetStatus.ANALYZING)
        asset.status = next_status.value
        asset.error = None
        await session.commit()
        return asset.id


async def process_claimed_asset_analysis(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    asset_id: uuid.UUID,
    drive: DriveGateway,
    claude: VisionAnalyzerGateway,
) -> None:
    """
    Milestone 3 stage: download media to temp file, run Claude vision analysis
    idempotently (skipping if analysis already exists), move Drive file to Processed,
    and advance asset to captioning.
    """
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

            # Move file from Drive Inbox -> Processed idempotently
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


async def run_process_cycle(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    drive: DriveGateway,
    claude: VisionAnalyzerGateway,
    max_items: int = 10,
) -> int:
    """Claim and process up to max_items ingested assets."""
    processed = 0
    for _ in range(max_items):
        claimed_id = await claim_next_asset_for_processing(session_maker)
        if claimed_id is None:
            break
        await process_claimed_asset_analysis(
            session_maker,
            asset_id=claimed_id,
            drive=drive,
            claude=claude,
        )
        processed += 1
    return processed
