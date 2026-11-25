from __future__ import annotations

import uuid

import structlog
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.assets.intent import parse_filename_intent
from app.assets.models import Asset, JobEvent
from app.assets.state import AssetStatus, EventLevel
from app.brands.models import Brand
from app.integrations.drive import DriveError, DriveGateway, classify_media_type

logger = structlog.get_logger(__name__)


async def ingest_brand_inbox(
    session: AsyncSession,
    *,
    brand: Brand,
    drive: DriveGateway,
) -> int:
    """
    Poll one active brand's Drive Inbox folder and insert new assets idempotently.
    Never creates duplicate rows on re-run (filtered in-memory + ON CONFLICT DO NOTHING).
    """
    remote_files = await drive.list_folder_media(brand.drive_inbox_folder_id)
    if not remote_files:
        return 0

    remote_ids = [f.id for f in remote_files]
    existing_ids = set(
        (
            await session.execute(
                select(Asset.drive_file_id).where(
                    Asset.brand_id == brand.id,
                    Asset.drive_file_id.in_(remote_ids),
                )
            )
        )
        .scalars()
        .all()
    )

    inserted = 0
    for remote in remote_files:
        if remote.id in existing_ids:
            continue
        media_type = classify_media_type(remote.mime_type)
        if media_type is None:
            continue

        sanitized_name, intent = parse_filename_intent(remote.name)
        new_id = uuid.uuid4()
        stmt = (
            pg_insert(Asset)
            .values(
                id=new_id,
                brand_id=brand.id,
                drive_file_id=remote.id,
                filename=sanitized_name,
                mime_type=remote.mime_type,
                media_type=media_type.value,
                intent=intent.model_dump(),
                status=AssetStatus.INGESTED.value,
            )
            .on_conflict_do_nothing(
                constraint="uq_assets_brand_drive_file",
            )
            .returning(Asset.id)
        )
        created_id = (await session.execute(stmt)).scalar_one_or_none()
        if created_id is not None:
            inserted += 1
            session.add(
                JobEvent(
                    kind="asset.ingested",
                    ref_id=created_id,
                    level=EventLevel.INFO.value,
                    message=f"Ingested '{sanitized_name}' from Google Drive",
                    payload={
                        "brand_id": str(brand.id),
                        "drive_file_id": remote.id,
                        "media_type": media_type.value,
                        "intent": intent.model_dump(),
                    },
                )
            )

    if inserted > 0:
        await session.commit()
    return inserted


async def run_ingest_cycle(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    drive: DriveGateway,
) -> int:
    """Poll all active brands' Drive Inbox folders."""
    async with session_maker() as session:
        brands = (
            (await session.execute(select(Brand).where(Brand.is_active.is_(True)))).scalars().all()
        )

    total_ingested = 0
    for brand in brands:
        async with session_maker() as session:
            try:
                count = await ingest_brand_inbox(session, brand=brand, drive=drive)
                total_ingested += count
            except DriveError as exc:
                await logger.awarning(
                    "brand_ingest_failed",
                    brand_id=str(brand.id),
                    brand_slug=brand.slug,
                    error=str(exc),
                )
                session.add(
                    JobEvent(
                        kind="ingest.error",
                        ref_id=brand.id,
                        level=EventLevel.ERROR.value,
                        message=f"Drive ingest failed for brand '{brand.slug}': {exc}",
                        payload={"brand_id": str(brand.id)},
                    )
                )
                await session.commit()
    return total_ingested
