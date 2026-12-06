from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Body, Request, status

from app.approvals.schemas import (
    ApprovalActionResponse,
    ApproveAssetRequest,
    CaptionEditRequest,
    RejectAssetRequest,
)
from app.approvals.service import (
    approve_asset,
    edit_pending_caption,
    reject_asset,
    retry_failed_asset,
)
from app.assets.schemas import (
    AssetDetailRead,
    AssetSummaryRead,
    CaptionRead,
    JobEventRead,
    TriggerJobResponse,
)
from app.assets.service import (
    get_asset_detail,
    list_assets,
    list_job_events,
    request_asset_regeneration,
)
from app.assets.state import AssetStatus, EventLevel, Platform
from app.core.deps import (
    CaptionWriterDep,
    ClaudeClientDep,
    CurrentSettings,
    CurrentUser,
    DBSession,
    DriveClientDep,
    MediaAnalyzerDep,
    NotifierDep,
    PageParamsDep,
    PlaygroundUser,
    PostizClientDep,
)
from app.core.pagination import PaginatedResponse
from app.worker.jobs.ingest import run_ingest_cycle
from app.worker.jobs.process import (
    generate_and_store_captions_for_asset,
    run_process_cycle,
)
from app.worker.jobs.submit import submit_approved_asset

assets_router = APIRouter(prefix="/assets", tags=["assets"])
ingest_router = APIRouter(prefix="/ingest", tags=["ingest"])
events_router = APIRouter(prefix="/events", tags=["events"])


@assets_router.get(
    "",
    response_model=PaginatedResponse[AssetSummaryRead],
    status_code=status.HTTP_200_OK,
)
async def list_assets_route(
    _user: CurrentUser,
    session: DBSession,
    page: PageParamsDep,
    brand_id: uuid.UUID | None = None,
    status: AssetStatus | None = None,
) -> PaginatedResponse[AssetSummaryRead]:
    return await list_assets(
        session,
        page,
        brand_id=brand_id,
        status_filter=status,
    )


@assets_router.get(
    "/{asset_id}",
    response_model=AssetDetailRead,
    status_code=status.HTTP_200_OK,
)
async def get_asset_detail_route(
    asset_id: uuid.UUID,
    _user: CurrentUser,
    session: DBSession,
) -> AssetDetailRead:
    return await get_asset_detail(session, asset_id)


@assets_router.patch(
    "/{asset_id}/captions/{platform}",
    response_model=CaptionRead,
    status_code=status.HTTP_200_OK,
)
async def patch_asset_caption_route(
    asset_id: uuid.UUID,
    platform: Platform,
    payload: CaptionEditRequest,
    _user: CurrentUser,
    session: DBSession,
) -> CaptionRead:
    return await edit_pending_caption(
        session,
        asset_id=asset_id,
        platform=platform,
        payload=payload,
    )


@assets_router.post(
    "/{asset_id}/approve",
    response_model=TriggerJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def approve_asset_route(
    asset_id: uuid.UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    user: CurrentUser,
    session: DBSession,
    postiz: PostizClientDep,
    payload: Annotated[ApproveAssetRequest | None, Body()] = None,
) -> TriggerJobResponse:
    from sqlalchemy import select

    from app.assets.intent import AssetIntent
    from app.assets.models import Asset
    from app.assets.scheduling import resolve_schedule_datetime
    from app.assets.service import get_asset_or_404
    from app.brands.models import Brand, BrandChannel

    effective_payload = payload or ApproveAssetRequest()
    # Resolve next channel slot at approve time when user chose timeslot (no manual time).
    if effective_payload.scheduled_for is None and effective_payload.use_channel_timeslot:
        asset = await get_asset_or_404(session, asset_id)
        brand = (
            await session.execute(select(Brand).where(Brand.id == asset.brand_id))
        ).scalar_one()
        channels = list(
            (
                await session.execute(
                    select(BrandChannel).where(
                        BrandChannel.brand_id == brand.id,
                        BrandChannel.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )
        # Force timeslot preference for this approval without persisting brand flag.
        brand_for_slot = SimpleNamespace(
            id=brand.id,
            timezone=brand.timezone,
            use_channel_timeslots=True,
            channels=channels,
        )
        resolution = await resolve_schedule_datetime(
            brand=brand_for_slot,  # type: ignore[arg-type]
            intent=AssetIntent.model_validate(asset.intent or {}),
            postiz=postiz,
            channels=channels,
        )
        effective_payload = ApproveAssetRequest(
            captions=effective_payload.captions,
            scheduled_for=resolution.chosen,
            use_channel_timeslot=True,
        )

    approved_user_id = None if user.id == uuid.UUID(int=0) else user.id
    await approve_asset(
        session,
        asset_id=asset_id,
        payload=effective_payload,
        approved_by_user_id=approved_user_id,
    )
    session_maker = request.app.state.session_maker
    background_tasks.add_task(
        submit_approved_asset,
        session_maker,
        asset_id=asset_id,
        postiz=postiz,
    )
    return TriggerJobResponse(
        accepted=True,
        message="Asset approved and submission enqueued",
    )


@assets_router.post(
    "/{asset_id}/reject",
    response_model=ApprovalActionResponse,
    status_code=status.HTTP_200_OK,
)
async def reject_asset_route(
    asset_id: uuid.UUID,
    payload: RejectAssetRequest,
    user: CurrentUser,
    session: DBSession,
) -> ApprovalActionResponse:
    rejected_user_id = None if user.id == uuid.UUID(int=0) else user.id
    updated = await reject_asset(
        session,
        asset_id=asset_id,
        payload=payload,
        rejected_by_user_id=rejected_user_id,
    )
    return ApprovalActionResponse(
        asset_id=updated.id,
        action="reject",
        status=AssetStatus(updated.status),
        message="Asset rejected",
    )


@assets_router.post(
    "/{asset_id}/regenerate",
    response_model=TriggerJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def regenerate_captions_route(
    asset_id: uuid.UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    _user: CurrentUser,
    session: DBSession,
    caption_writer: CaptionWriterDep,
    postiz: PostizClientDep,
    notifier: NotifierDep,
    settings: CurrentSettings,
) -> TriggerJobResponse:
    await request_asset_regeneration(session, asset_id)
    session_maker = request.app.state.session_maker
    background_tasks.add_task(
        generate_and_store_captions_for_asset,
        session_maker,
        asset_id=asset_id,
        caption_writer=caption_writer,
        postiz=postiz,
        notifier=notifier,
        settings=settings,
        force_regenerate=True,
    )
    return TriggerJobResponse(
        accepted=True,
        message="Caption regeneration enqueued",
    )


@assets_router.post(
    "/{asset_id}/retry",
    response_model=TriggerJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_asset_route(
    asset_id: uuid.UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    _user: PlaygroundUser,
    session: DBSession,
    drive: DriveClientDep,
    analyzer: MediaAnalyzerDep,
    caption_writer: CaptionWriterDep,
    postiz: PostizClientDep,
    notifier: NotifierDep,
    settings: CurrentSettings,
) -> TriggerJobResponse:
    _asset, target_job = await retry_failed_asset(session, asset_id=asset_id)
    session_maker = request.app.state.session_maker
    if target_job == "submit":
        background_tasks.add_task(
            submit_approved_asset,
            session_maker,
            asset_id=asset_id,
            postiz=postiz,
        )
    else:
        background_tasks.add_task(
            run_process_cycle,
            session_maker,
            drive=drive,
            analyzer=analyzer,
            caption_writer=caption_writer,
            postiz=postiz,
            notifier=notifier,
            settings=settings,
        )
    return TriggerJobResponse(
        accepted=True,
        message=f"Retry enqueued ({target_job})",
    )


@ingest_router.post(
    "/run",
    response_model=TriggerJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def trigger_ingest_route(
    _user: CurrentUser,
    request: Request,
    background_tasks: BackgroundTasks,
    drive: DriveClientDep,
) -> TriggerJobResponse:
    session_maker = request.app.state.session_maker
    background_tasks.add_task(run_ingest_cycle, session_maker, drive=drive)
    return TriggerJobResponse(
        accepted=True,
        message="Ingest cycle enqueued",
    )


@events_router.get(
    "",
    response_model=PaginatedResponse[JobEventRead],
    status_code=status.HTTP_200_OK,
)
async def list_events_route(
    _user: CurrentUser,
    session: DBSession,
    page: PageParamsDep,
    kind: str | None = None,
    level: EventLevel | None = None,
    ref_id: uuid.UUID | None = None,
) -> PaginatedResponse[JobEventRead]:
    return await list_job_events(
        session,
        page,
        kind=kind,
        level=level,
        ref_id=ref_id,
    )
