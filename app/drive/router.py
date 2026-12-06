from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Form, Query, Request, status

from app.core.deps import (
    CaptionWriterDep,
    CurrentSettings,
    DBSession,
    DriveClientDep,
    MediaAnalyzerDep,
    NotifierDep,
    PlaygroundUser,
    PostizClientDep,
)
from app.drive.schemas import (
    DriveFoldersUpdateResponse,
    DrivePublishNowResponse,
    DriveStatusResponse,
    DriveSyncNowResponse,
)
from app.drive.service import (
    configure_brand_drive_folders,
    get_drive_status,
    run_drive_publish_now,
    run_drive_sync_now,
)

router = APIRouter(prefix="/drive", tags=["drive"])


@router.get(
    "/status",
    response_model=DriveStatusResponse,
    status_code=status.HTTP_200_OK,
    summary="Check Google Drive service account credentials and folder access",
)
async def drive_status_route(
    _user: PlaygroundUser,
    session: DBSession,
    drive: DriveClientDep,
    settings: CurrentSettings,
) -> DriveStatusResponse:
    return await get_drive_status(session, drive=drive, settings=settings)


@router.put(
    "/folders",
    response_model=DriveFoldersUpdateResponse,
    status_code=status.HTTP_200_OK,
    summary="Set Google Drive Inbox & Processed folders (accepts Drive links or folder IDs)",
)
async def configure_drive_folders_route(
    _user: PlaygroundUser,
    session: DBSession,
    drive: DriveClientDep,
    inbox_folder: Annotated[
        str,
        Form(description="Google Drive Inbox folder URL or folder ID"),
    ],
    processed_folder: Annotated[
        str,
        Form(description="Google Drive Processed folder URL or folder ID"),
    ],
    brand_slug: Annotated[
        str | None,
        Form(description="Optional brand slug (defaults to 'savanna-craft')"),
    ] = None,
    brand_name: Annotated[
        str | None,
        Form(description="Optional display name if creating a new brand"),
    ] = None,
    voice: Annotated[
        str | None,
        Form(description="Optional brand voice override"),
    ] = None,
    hashtags_always: Annotated[
        str | None,
        Form(description="Optional comma-separated required hashtags (e.g. '#SavannaCraft')"),
    ] = None,
) -> DriveFoldersUpdateResponse:
    return await configure_brand_drive_folders(
        session,
        drive=drive,
        inbox_folder_raw=inbox_folder,
        processed_folder_raw=processed_folder,
        brand_slug_raw=brand_slug,
        brand_name_raw=brand_name,
        voice=voice,
        hashtags_always=hashtags_always,
    )


@router.post(
    "/sync-now",
    response_model=DriveSyncNowResponse,
    status_code=status.HTTP_200_OK,
    summary="Sync one brand Inbox: analyze + caption, then schedule (auto) or leave pending",
)
async def drive_sync_now_route(
    _user: PlaygroundUser,
    request: Request,
    drive: DriveClientDep,
    analyzer: MediaAnalyzerDep,
    caption_writer: CaptionWriterDep,
    postiz: PostizClientDep,
    notifier: NotifierDep,
    settings: CurrentSettings,
    brand_id: Annotated[uuid.UUID, Query(description="Sidecar brand to sync")],
    max_items: Annotated[int, Query(ge=1, le=20)] = 5,
) -> DriveSyncNowResponse:
    session_maker = request.app.state.session_maker
    return await run_drive_sync_now(
        session_maker,
        brand_id=brand_id,
        drive=drive,
        analyzer=analyzer,
        caption_writer=caption_writer,
        postiz=postiz,
        notifier=notifier,
        settings=settings,
        max_items=max_items,
    )


@router.post(
    "/publish-now",
    response_model=DrivePublishNowResponse,
    status_code=status.HTTP_200_OK,
    summary="Publish one brand's pending assets using channel find-slot (no fixed +5m offset)",
)
async def drive_publish_now_route(
    _user: PlaygroundUser,
    request: Request,
    postiz: PostizClientDep,
    settings: CurrentSettings,
    brand_id: Annotated[uuid.UUID, Query(description="Sidecar brand to publish")],
    max_items: Annotated[int, Query(ge=1, le=20)] = 5,
) -> DrivePublishNowResponse:
    session_maker = request.app.state.session_maker
    return await run_drive_publish_now(
        session_maker,
        brand_id=brand_id,
        postiz=postiz,
        settings=settings,
        max_items=max_items,
    )
