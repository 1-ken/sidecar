from __future__ import annotations

import uuid

from fastapi import APIRouter, BackgroundTasks, Request, status

from app.assets.schemas import (
    AssetDetailRead,
    AssetSummaryRead,
    JobEventRead,
    TriggerJobResponse,
)
from app.assets.service import (
    get_asset_detail,
    list_assets,
    list_job_events,
    request_asset_regeneration,
)
from app.assets.state import AssetStatus, EventLevel
from app.core.deps import (
    ClaudeClientDep,
    CurrentUser,
    DBSession,
    DriveClientDep,
    PageParamsDep,
)
from app.core.pagination import PaginatedResponse
from app.worker.jobs.ingest import run_ingest_cycle
from app.worker.jobs.process import generate_and_store_captions_for_asset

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
    claude: ClaudeClientDep,
) -> TriggerJobResponse:
    await request_asset_regeneration(session, asset_id)
    session_maker = request.app.state.session_maker
    background_tasks.add_task(
        generate_and_store_captions_for_asset,
        session_maker,
        asset_id=asset_id,
        claude=claude,
    )
    return TriggerJobResponse(
        accepted=True,
        message="Caption regeneration enqueued",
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
