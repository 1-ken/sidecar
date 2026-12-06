from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.approvals.notifier import Notifier
from app.assets.models import JobEvent
from app.assets.state import EventLevel
from app.brands.models import Brand, BrandChannel
from app.brands.schemas import (
    BrandChannelRead,
    BrandChannelsUpdateRequest,
    BrandCreateRequest,
    BrandRead,
    BrandRunResponse,
    BrandUpdateRequest,
    PostizChannelDiscoveryItem,
)
from app.core.config import Settings, default_brand_automation_mode
from app.core.errors import (
    ConflictError,
    NotFoundError,
    UpstreamIntegrationError,
    ValidationDomainError,
)
from app.core.pagination import PageParams, PaginatedResponse
from app.integrations.ai import CaptionWriter, MediaAnalyzer
from app.integrations.drive import (
    DriveGateway,
    extract_drive_folder_id,
    is_placeholder_folder_id,
)
from app.integrations.postiz import PostizClient, PostizError
from app.worker.jobs.ingest import run_ingest_cycle
from app.worker.jobs.process import run_process_cycle


def _require_drive_folder_id(raw: str, *, field: str) -> str:
    folder_id = extract_drive_folder_id(raw)
    if not folder_id or is_placeholder_folder_id(folder_id):
        raise ValidationDomainError(
            f"{field} must be a Drive folder ID or folder URL"
        )
    return folder_id


async def get_brand_or_404(session: AsyncSession, brand_id: uuid.UUID) -> Brand:
    stmt = select(Brand).options(selectinload(Brand.channels)).where(Brand.id == brand_id)
    brand = (await session.execute(stmt)).scalar_one_or_none()
    if brand is None:
        raise NotFoundError(f"Brand '{brand_id}' not found")
    return brand


async def list_brands(
    session: AsyncSession,
    page: PageParams,
    *,
    active_only: bool = False,
) -> PaginatedResponse[BrandRead]:
    count_stmt = select(func.count()).select_from(Brand)
    items_stmt = (
        select(Brand)
        .options(selectinload(Brand.channels))
        .order_by(Brand.created_at.desc())
        .limit(page.limit)
        .offset(page.offset)
    )
    if active_only:
        count_stmt = count_stmt.where(Brand.is_active.is_(True))
        items_stmt = items_stmt.where(Brand.is_active.is_(True))

    total = int((await session.execute(count_stmt)).scalar_one())
    rows = (await session.execute(items_stmt)).scalars().all()
    return PaginatedResponse[BrandRead](
        items=[BrandRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


async def create_brand(
    session: AsyncSession,
    payload: BrandCreateRequest,
    *,
    settings: Settings | None = None,
) -> BrandRead:
    existing = (
        await session.execute(select(Brand).where(Brand.slug == payload.slug))
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(f"Brand with slug '{payload.slug}' already exists")

    automation_mode = payload.automation_mode
    if "automation_mode" not in payload.model_fields_set and settings is not None:
        automation_mode = default_brand_automation_mode(settings.approval_mode)

    brand = Brand(
        name=payload.name.strip(),
        slug=payload.slug,
        guide=payload.guide.model_dump(),
        drive_inbox_folder_id=_require_drive_folder_id(
            payload.drive_inbox_folder_id, field="drive_inbox_folder_id"
        ),
        drive_processed_folder_id=_require_drive_folder_id(
            payload.drive_processed_folder_id, field="drive_processed_folder_id"
        ),
        is_active=payload.is_active,
        automation_mode=automation_mode,
        daily_run_time=payload.daily_run_time,
        timezone=payload.timezone,
        use_channel_timeslots=payload.use_channel_timeslots,
        max_media_bytes=payload.max_media_bytes,
    )
    session.add(brand)
    await session.flush()
    session.add(
        JobEvent(
            kind="brand.created",
            ref_id=brand.id,
            level=EventLevel.INFO.value,
            message=f"Created brand '{brand.name}' ({brand.slug})",
            payload={"slug": brand.slug},
        )
    )
    await session.commit()
    reloaded = await get_brand_or_404(session, brand.id)
    return BrandRead.model_validate(reloaded)


async def update_brand(
    session: AsyncSession,
    brand_id: uuid.UUID,
    payload: BrandUpdateRequest,
) -> BrandRead:
    brand = await get_brand_or_404(session, brand_id)

    if payload.slug is not None and payload.slug != brand.slug:
        conflict = (
            await session.execute(select(Brand).where(Brand.slug == payload.slug))
        ).scalar_one_or_none()
        if conflict is not None:
            raise ConflictError(f"Brand with slug '{payload.slug}' already exists")
        brand.slug = payload.slug

    if payload.name is not None:
        brand.name = payload.name.strip()
    if payload.guide is not None:
        brand.guide = payload.guide.model_dump()
    if payload.drive_inbox_folder_id is not None:
        brand.drive_inbox_folder_id = _require_drive_folder_id(
            payload.drive_inbox_folder_id, field="drive_inbox_folder_id"
        )
    if payload.drive_processed_folder_id is not None:
        brand.drive_processed_folder_id = _require_drive_folder_id(
            payload.drive_processed_folder_id, field="drive_processed_folder_id"
        )
    if payload.is_active is not None:
        brand.is_active = payload.is_active
    if payload.automation_mode is not None:
        brand.automation_mode = payload.automation_mode
    if "daily_run_time" in payload.model_fields_set:
        brand.daily_run_time = payload.daily_run_time
    if payload.timezone is not None:
        brand.timezone = payload.timezone
    if payload.use_channel_timeslots is not None:
        brand.use_channel_timeslots = payload.use_channel_timeslots
    if "max_media_bytes" in payload.model_fields_set:
        brand.max_media_bytes = payload.max_media_bytes

    session.add(
        JobEvent(
            kind="brand.updated",
            ref_id=brand.id,
            level=EventLevel.INFO.value,
            message=f"Updated brand '{brand.name}'",
            payload={
                "slug": brand.slug,
                "automation_mode": brand.automation_mode,
                "daily_run_time": brand.daily_run_time,
                "timezone": brand.timezone,
                "use_channel_timeslots": brand.use_channel_timeslots,
                "max_media_bytes": brand.max_media_bytes,
            },
        )
    )
    await session.commit()
    reloaded = await get_brand_or_404(session, brand.id)
    return BrandRead.model_validate(reloaded)


async def list_postiz_channels_for_brand(
    session: AsyncSession,
    *,
    brand_id: uuid.UUID,
    postiz: PostizClient,
) -> list[PostizChannelDiscoveryItem]:
    brand = await get_brand_or_404(session, brand_id)
    mapped_ids = {ch.postiz_integration_id for ch in brand.channels if ch.is_active}

    try:
        integrations = await postiz.list_integrations()
    except PostizError as exc:
        raise UpstreamIntegrationError(
            f"Failed to fetch Postiz integrations: {exc}",
            details={"brand_id": str(brand_id)},
        ) from exc

    return [
        PostizChannelDiscoveryItem(
            id=item.id,
            name=item.name,
            identifier=item.identifier,
            supported_platform=item.mapped_platform,
            disabled=item.disabled,
            profile=item.profile,
            picture=item.picture,
            currently_mapped=item.id in mapped_ids,
        )
        for item in integrations
    ]


async def upsert_brand_channels(
    session: AsyncSession,
    *,
    brand_id: uuid.UUID,
    payload: BrandChannelsUpdateRequest,
    postiz: PostizClient,
) -> list[BrandChannelRead]:
    brand = await get_brand_or_404(session, brand_id)

    try:
        integrations = await postiz.list_integrations()
    except PostizError as exc:
        raise UpstreamIntegrationError(
            f"Failed to verify Postiz integrations before mapping: {exc}",
            details={"brand_id": str(brand_id)},
        ) from exc

    by_id = {item.id: item for item in integrations}
    for req_ch in payload.channels:
        remote = by_id.get(req_ch.postiz_integration_id)
        if remote is None:
            raise ValidationDomainError(
                f"Postiz integration '{req_ch.postiz_integration_id}' does not exist",
                details={"postiz_integration_id": req_ch.postiz_integration_id},
            )
        if remote.disabled:
            raise ValidationDomainError(
                f"Postiz integration '{remote.name}' is disabled in Postiz",
                details={"postiz_integration_id": remote.id},
            )
        if remote.mapped_platform != req_ch.platform.value:
            raise ValidationDomainError(
                f"Postiz integration '{remote.name}' (identifier='{remote.identifier}') "
                f"cannot be mapped to platform '{req_ch.platform.value}'",
                details={
                    "postiz_integration_id": remote.id,
                    "identifier": remote.identifier,
                    "expected_platform": req_ch.platform.value,
                },
            )

    existing_by_platform = {ch.platform: ch for ch in brand.channels}
    for req_ch in payload.channels:
        existing = existing_by_platform.get(req_ch.platform.value)
        if existing is not None:
            existing.postiz_integration_id = req_ch.postiz_integration_id
            existing.is_active = req_ch.is_active
        else:
            brand.channels.append(
                BrandChannel(
                    brand_id=brand.id,
                    platform=req_ch.platform.value,
                    postiz_integration_id=req_ch.postiz_integration_id,
                    is_active=req_ch.is_active,
                )
            )

    session.add(
        JobEvent(
            kind="brand.channels_mapped",
            ref_id=brand.id,
            level=EventLevel.INFO.value,
            message=f"Updated channel mappings for brand '{brand.name}'",
            payload={
                "channels": [
                    {
                        "platform": c.platform.value,
                        "postiz_integration_id": c.postiz_integration_id,
                        "is_active": c.is_active,
                    }
                    for c in payload.channels
                ]
            },
        )
    )
    await session.commit()
    reloaded = await get_brand_or_404(session, brand.id)
    return [BrandChannelRead.model_validate(ch) for ch in reloaded.channels]


async def run_brand_pipeline(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    brand_id: uuid.UUID,
    drive: DriveGateway,
    analyzer: MediaAnalyzer,
    caption_writer: CaptionWriter,
    postiz: PostizClient | None,
    notifier: Notifier | None,
    settings: Settings,
    max_items: int = 10,
) -> BrandRunResponse:
    """Force Drive ingest for one brand and process a batch of pending assets."""
    async with session_maker() as session:
        await get_brand_or_404(session, brand_id)

    ingested = await run_ingest_cycle(
        session_maker,
        drive=drive,
        brand_id=brand_id,
        force=True,
    )
    processed = await run_process_cycle(
        session_maker,
        drive=drive,
        analyzer=analyzer,
        caption_writer=caption_writer,
        postiz=postiz,
        notifier=notifier,
        settings=settings,
        max_items=max_items,
        brand_id=brand_id,
    )

    async with session_maker() as session:
        reloaded = await get_brand_or_404(session, brand_id)
        last_run = reloaded.last_run_at or datetime.now(UTC)
        return BrandRunResponse(
            brand_id=reloaded.id,
            brand_slug=reloaded.slug,
            ingested_count=ingested,
            processed_count=processed,
            last_run_at=last_run,
        )
