from __future__ import annotations

import uuid

from fastapi import APIRouter, Request, status

from app.brands.schemas import (
    BrandChannelRead,
    BrandChannelsUpdateRequest,
    BrandCreateRequest,
    BrandRead,
    BrandRunResponse,
    BrandUpdateRequest,
    PostizChannelDiscoveryItem,
)
from app.brands.service import (
    create_brand,
    get_brand_or_404,
    list_brands,
    list_postiz_channels_for_brand,
    run_brand_pipeline,
    update_brand,
    upsert_brand_channels,
)
from app.core.deps import (
    CaptionWriterDep,
    CurrentSettings,
    CurrentUser,
    DBSession,
    DriveClientDep,
    MediaAnalyzerDep,
    NotifierDep,
    PageParamsDep,
    PostizClientDep,
)
from app.core.pagination import PaginatedResponse

router = APIRouter(prefix="/brands", tags=["brands"])


@router.get(
    "",
    response_model=PaginatedResponse[BrandRead],
    status_code=status.HTTP_200_OK,
)
async def get_brands_route(
    _user: CurrentUser,
    session: DBSession,
    page: PageParamsDep,
    active_only: bool = False,
) -> PaginatedResponse[BrandRead]:
    return await list_brands(session, page, active_only=active_only)


@router.post(
    "",
    response_model=BrandRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_brand_route(
    _user: CurrentUser,
    session: DBSession,
    payload: BrandCreateRequest,
    settings: CurrentSettings,
) -> BrandRead:
    return await create_brand(session, payload, settings=settings)


@router.get(
    "/{brand_id}",
    response_model=BrandRead,
    status_code=status.HTTP_200_OK,
)
async def get_brand_route(
    brand_id: uuid.UUID,
    _user: CurrentUser,
    session: DBSession,
) -> BrandRead:
    brand = await get_brand_or_404(session, brand_id)
    return BrandRead.model_validate(brand)


@router.patch(
    "/{brand_id}",
    response_model=BrandRead,
    status_code=status.HTTP_200_OK,
)
async def update_brand_route(
    brand_id: uuid.UUID,
    payload: BrandUpdateRequest,
    _user: CurrentUser,
    session: DBSession,
) -> BrandRead:
    return await update_brand(session, brand_id, payload)


@router.get(
    "/{brand_id}/postiz-channels",
    response_model=list[PostizChannelDiscoveryItem],
    status_code=status.HTTP_200_OK,
)
async def get_brand_postiz_channels_route(
    brand_id: uuid.UUID,
    _user: CurrentUser,
    session: DBSession,
    postiz: PostizClientDep,
) -> list[PostizChannelDiscoveryItem]:
    return await list_postiz_channels_for_brand(
        session,
        brand_id=brand_id,
        postiz=postiz,
    )


@router.put(
    "/{brand_id}/channels",
    response_model=list[BrandChannelRead],
    status_code=status.HTTP_200_OK,
)
async def put_brand_channels_route(
    brand_id: uuid.UUID,
    payload: BrandChannelsUpdateRequest,
    _user: CurrentUser,
    session: DBSession,
    postiz: PostizClientDep,
) -> list[BrandChannelRead]:
    return await upsert_brand_channels(
        session,
        brand_id=brand_id,
        payload=payload,
        postiz=postiz,
    )


@router.post(
    "/{brand_id}/run",
    response_model=BrandRunResponse,
    status_code=status.HTTP_200_OK,
    summary="Force Drive ingest + process for one brand (counts as today's daily run)",
)
async def run_brand_route(
    brand_id: uuid.UUID,
    request: Request,
    _user: CurrentUser,
    drive: DriveClientDep,
    analyzer: MediaAnalyzerDep,
    caption_writer: CaptionWriterDep,
    postiz: PostizClientDep,
    notifier: NotifierDep,
    settings: CurrentSettings,
) -> BrandRunResponse:
    session_maker = request.app.state.session_maker
    return await run_brand_pipeline(
        session_maker,
        brand_id=brand_id,
        drive=drive,
        analyzer=analyzer,
        caption_writer=caption_writer,
        postiz=postiz,
        notifier=notifier,
        settings=settings,
    )
