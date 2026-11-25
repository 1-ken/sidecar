from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.assets.models import Asset, JobEvent
from app.assets.schemas import (
    AssetDetailRead,
    AssetSummaryRead,
    CaptionRead,
    JobEventRead,
)
from app.assets.state import AssetStatus, EventLevel, assert_transition
from app.core.errors import NotFoundError
from app.core.pagination import PageParams, PaginatedResponse


async def get_asset_or_404(session: AsyncSession, asset_id: uuid.UUID) -> Asset:
    stmt = select(Asset).options(selectinload(Asset.captions)).where(Asset.id == asset_id)
    asset = (await session.execute(stmt)).scalar_one_or_none()
    if asset is None:
        raise NotFoundError(f"Asset '{asset_id}' not found")
    return asset


async def list_assets(
    session: AsyncSession,
    page: PageParams,
    *,
    brand_id: uuid.UUID | None = None,
    status_filter: AssetStatus | None = None,
) -> PaginatedResponse[AssetSummaryRead]:
    count_stmt = select(func.count()).select_from(Asset)
    items_stmt = (
        select(Asset).order_by(Asset.created_at.desc()).limit(page.limit).offset(page.offset)
    )

    if brand_id is not None:
        count_stmt = count_stmt.where(Asset.brand_id == brand_id)
        items_stmt = items_stmt.where(Asset.brand_id == brand_id)
    if status_filter is not None:
        count_stmt = count_stmt.where(Asset.status == status_filter.value)
        items_stmt = items_stmt.where(Asset.status == status_filter.value)

    total = int((await session.execute(count_stmt)).scalar_one())
    rows = (await session.execute(items_stmt)).scalars().all()
    return PaginatedResponse[AssetSummaryRead](
        items=[AssetSummaryRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


async def get_asset_detail(
    session: AsyncSession,
    asset_id: uuid.UUID,
) -> AssetDetailRead:
    asset = await get_asset_or_404(session, asset_id)
    events_stmt = (
        select(JobEvent)
        .where(JobEvent.ref_id == asset.id)
        .order_by(JobEvent.created_at.desc())
        .limit(50)
    )
    events = (await session.execute(events_stmt)).scalars().all()

    base = AssetSummaryRead.model_validate(asset)
    return AssetDetailRead(
        **base.model_dump(),
        analysis=asset.analysis,
        postiz_media=asset.postiz_media,
        captions=[CaptionRead.model_validate(c) for c in asset.captions],
        events=[JobEventRead.model_validate(ev) for ev in events],
    )


async def list_job_events(
    session: AsyncSession,
    page: PageParams,
    *,
    kind: str | None = None,
    level: EventLevel | None = None,
    ref_id: uuid.UUID | None = None,
) -> PaginatedResponse[JobEventRead]:
    count_stmt = select(func.count()).select_from(JobEvent)
    items_stmt = (
        select(JobEvent).order_by(JobEvent.created_at.desc()).limit(page.limit).offset(page.offset)
    )

    if kind is not None:
        count_stmt = count_stmt.where(JobEvent.kind == kind)
        items_stmt = items_stmt.where(JobEvent.kind == kind)
    if level is not None:
        count_stmt = count_stmt.where(JobEvent.level == level.value)
        items_stmt = items_stmt.where(JobEvent.level == level.value)
    if ref_id is not None:
        count_stmt = count_stmt.where(JobEvent.ref_id == ref_id)
        items_stmt = items_stmt.where(JobEvent.ref_id == ref_id)

    total = int((await session.execute(count_stmt)).scalar_one())
    rows = (await session.execute(items_stmt)).scalars().all()
    return PaginatedResponse[JobEventRead](
        items=[JobEventRead.model_validate(row) for row in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


async def request_asset_regeneration(
    session: AsyncSession,
    asset_id: uuid.UUID,
) -> Asset:
    """Transition an asset back to captioning so a new caption version is generated."""
    asset = await get_asset_or_404(session, asset_id)
    if asset.status != AssetStatus.CAPTIONING.value:
        asset.status = assert_transition(asset.status, AssetStatus.CAPTIONING).value
    asset.error = None
    session.add(
        JobEvent(
            kind="caption.regenerate_requested",
            ref_id=asset.id,
            level=EventLevel.INFO.value,
            message=f"Requested caption regeneration for '{asset.filename}'",
            payload={"asset_id": str(asset.id)},
        )
    )
    await session.commit()
    await session.refresh(asset)
    return asset
