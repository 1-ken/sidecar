from __future__ import annotations

import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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


def _brand_zoneinfo(timezone_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone_name or "UTC")
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def brand_should_run_ingest(
    brand: Brand,
    *,
    now_utc: datetime | None = None,
    force: bool = False,
) -> bool:
    """
    Decide whether this brand's Inbox should be polled on this tick.

    - force=True (manual /run): always
    - daily_run_time is None: continuous poll (every tick)
    - else: local time >= daily_run_time and last_run_at is not already today in brand TZ
    """
    if force:
        return True
    if not brand.daily_run_time:
        return True

    now = now_utc or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    zone = _brand_zoneinfo(brand.timezone)
    local_now = now.astimezone(zone)
    try:
        hour_str, minute_str = brand.daily_run_time.split(":", maxsplit=1)
        run_hour = int(hour_str)
        run_minute = int(minute_str)
    except (ValueError, AttributeError):
        return True

    if (local_now.hour, local_now.minute) < (run_hour, run_minute):
        return False

    if brand.last_run_at is not None:
        last = brand.last_run_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        last_local = last.astimezone(zone)
        if last_local.date() == local_now.date():
            return False
    return True


async def ingest_brand_inbox(
    session: AsyncSession,
    *,
    brand: Brand,
    drive: DriveGateway,
    mark_run: bool = False,
) -> int:
    """
    Poll one active brand's Drive Inbox folder and insert new assets idempotently.
    Never creates duplicate rows on re-run (filtered in-memory + ON CONFLICT DO NOTHING).
    """
    remote_files = await drive.list_folder_media(
        brand.drive_inbox_folder_id,
        max_bytes=brand.max_media_bytes,
    )
    inserted = 0
    if remote_files:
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

    if mark_run:
        # Refresh brand in this session so last_run_at persists
        db_brand = (
            await session.execute(select(Brand).where(Brand.id == brand.id))
        ).scalar_one()
        db_brand.last_run_at = datetime.now(UTC)
        session.add(
            JobEvent(
                kind="ingest.daily_run",
                ref_id=brand.id,
                level=EventLevel.INFO.value,
                message=f"Marked daily/manual Drive ingest for brand '{brand.slug}'",
                payload={
                    "brand_id": str(brand.id),
                    "daily_run_time": brand.daily_run_time,
                    "timezone": brand.timezone,
                    "inserted": inserted,
                },
            )
        )
        await session.commit()
    elif inserted > 0:
        await session.commit()
    return inserted


async def run_ingest_cycle(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    drive: DriveGateway,
    brand_id: uuid.UUID | None = None,
    force: bool = False,
) -> int:
    """
    Poll active brands' Drive Inbox folders.

    When brand_id is set, only that brand is considered (used by POST /brands/{id}/run).
    force=True bypasses daily_run_time gating (manual run).
    """
    async with session_maker() as session:
        stmt = select(Brand).where(Brand.is_active.is_(True))
        if brand_id is not None:
            stmt = stmt.where(Brand.id == brand_id)
        brands = (await session.execute(stmt)).scalars().all()

    total_ingested = 0
    now_utc = datetime.now(UTC)
    for brand in brands:
        if not brand_should_run_ingest(brand, now_utc=now_utc, force=force):
            continue
        mark_run = force or bool(brand.daily_run_time)
        async with session_maker() as session:
            try:
                count = await ingest_brand_inbox(
                    session,
                    brand=brand,
                    drive=drive,
                    mark_run=mark_run,
                )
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
