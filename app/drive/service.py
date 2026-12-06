from __future__ import annotations

import asyncio
import re
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.approvals.notifier import Notifier
from app.approvals.schemas import ApproveAssetRequest
from app.approvals.service import approve_asset
from app.assets.models import Asset, Caption
from app.assets.state import AssetStatus, Platform
from app.brands.models import Brand
from app.brands.schemas import BrandGuide, HashtagRules
from app.core.config import Settings
from app.core.errors import NotFoundError, ValidationDomainError
from app.drive.schemas import (
    BrandDriveStatus,
    DriveFoldersUpdateResponse,
    DrivePublishNowResponse,
    DriveStatusResponse,
    DriveSyncNowResponse,
    SyncedDriveAssetRead,
)

from app.integrations.ai import CaptionWriter, MediaAnalyzer
from app.integrations.drive import (
    DriveGateway,
    extract_drive_folder_id,
    inspect_drive_credentials_file,
    is_placeholder_folder_id,
)
from app.integrations.postiz import PostizClient
from app.scripts.seed import SAMPLE_BRAND_GUIDE
from app.worker.jobs.ingest import run_ingest_cycle
from app.worker.jobs.process import run_process_cycle

_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _split_csv(raw: str | None) -> list[str]:
    if raw is None:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


async def _probe_brand_folders(
    drive: DriveGateway,
    *,
    inbox_folder_id: str,
    processed_folder_id: str,
) -> tuple[bool, int | None, bool, str | None]:
    if is_placeholder_folder_id(inbox_folder_id) or is_placeholder_folder_id(processed_folder_id):
        return (
            False,
            None,
            False,
            "Folder IDs are still placeholders; configure them via PUT /api/v1/drive/folders",
        )
    try:
        inbox_files = await drive.list_folder_media(inbox_folder_id)
    except Exception as exc:
        return False, None, False, f"Inbox folder check failed: {exc}"

    try:
        await drive.list_folder_media(processed_folder_id)
    except Exception as exc:
        return True, len(inbox_files), False, f"Processed folder check failed: {exc}"

    return True, len(inbox_files), True, None


async def get_drive_status(
    session: AsyncSession,
    *,
    drive: DriveGateway,
    settings: Settings,
) -> DriveStatusResponse:
    creds = await asyncio.to_thread(
        inspect_drive_credentials_file,
        settings.google_credentials_file,
    )
    brands = (
        (
            await session.execute(
                select(Brand).where(Brand.is_active.is_(True)).order_by(Brand.created_at.asc())
            )
        )
        .scalars()
        .all()
    )

    brand_items: list[BrandDriveStatus] = []
    for brand in brands:
        configured = not (
            is_placeholder_folder_id(brand.drive_inbox_folder_id)
            or is_placeholder_folder_id(brand.drive_processed_folder_id)
        )
        inbox_ok = False
        inbox_count: int | None = None
        proc_ok = False
        err: str | None = None
        if configured:
            inbox_ok, inbox_count, proc_ok, err = await _probe_brand_folders(
                drive,
                inbox_folder_id=brand.drive_inbox_folder_id,
                processed_folder_id=brand.drive_processed_folder_id,
            )
        else:
            err = "Unconfigured folder IDs (run PUT /api/v1/drive/folders)"

        brand_items.append(
            BrandDriveStatus(
                brand_id=brand.id,
                slug=brand.slug,
                name=brand.name,
                inbox_folder_id=brand.drive_inbox_folder_id,
                processed_folder_id=brand.drive_processed_folder_id,
                configured=configured,
                inbox_reachable=inbox_ok,
                inbox_media_count=inbox_count,
                processed_reachable=proc_ok,
                error=err,
            )
        )

    return DriveStatusResponse(
        drive_enabled=settings.drive_enabled,
        credentials_found=creds.found,
        credentials_path=creds.credentials_path,
        service_account_email=creds.service_account_email,
        project_id=creds.project_id,
        credentials_error=creds.error,
        brands=brand_items,
    )


async def configure_brand_drive_folders(
    session: AsyncSession,
    *,
    drive: DriveGateway,
    inbox_folder_raw: str,
    processed_folder_raw: str,
    brand_slug_raw: str | None = None,
    brand_name_raw: str | None = None,
    voice: str | None = None,
    hashtags_always: str | None = None,
) -> DriveFoldersUpdateResponse:
    inbox_id = extract_drive_folder_id(inbox_folder_raw)
    processed_id = extract_drive_folder_id(processed_folder_raw)
    if not inbox_id or is_placeholder_folder_id(inbox_id):
        raise ValidationDomainError("Valid Google Drive Inbox folder link or ID is required")
    if not processed_id or is_placeholder_folder_id(processed_id):
        raise ValidationDomainError("Valid Google Drive Processed folder link or ID is required")
    if inbox_id == processed_id:
        raise ValidationDomainError(
            "Inbox folder and Processed folder must be two different Google Drive folders"
        )

    slug = (brand_slug_raw or "").strip().lower() or "savanna-craft"
    if not _SLUG_RE.match(slug):
        raise ValidationDomainError(
            "brand_slug must be lowercase alphanumeric with hyphens (e.g. 'my-brand')"
        )
    display_name = (brand_name_raw or "").strip() or slug.replace("-", " ").title()

    brand = (await session.execute(select(Brand).where(Brand.slug == slug))).scalar_one_or_none()
    if brand is None:
        base_guide = BrandGuide.model_validate(SAMPLE_BRAND_GUIDE)
        if voice and voice.strip():
            base_guide.voice = voice.strip()
        if hashtags_always and hashtags_always.strip():
            base_guide.hashtags = HashtagRules(
                always=_split_csv(hashtags_always),
                pool=list(base_guide.hashtags.pool),
            )
        brand = Brand(
            name=display_name,
            slug=slug,
            guide=base_guide.model_dump(),
            drive_inbox_folder_id=inbox_id,
            drive_processed_folder_id=processed_id,
            is_active=True,
        )
        session.add(brand)
    else:
        brand.drive_inbox_folder_id = inbox_id
        brand.drive_processed_folder_id = processed_id
        brand.is_active = True
        if (voice and voice.strip()) or (hashtags_always and hashtags_always.strip()):
            updated_guide = BrandGuide.model_validate(brand.guide)
            if voice and voice.strip():
                updated_guide.voice = voice.strip()
            if hashtags_always and hashtags_always.strip():
                updated_guide.hashtags = HashtagRules(
                    always=_split_csv(hashtags_always),
                    pool=list(updated_guide.hashtags.pool),
                )
            brand.guide = updated_guide.model_dump()
        if brand_name_raw and brand_name_raw.strip():
            brand.name = brand_name_raw.strip()

    await session.commit()
    await session.refresh(brand)

    inbox_ok, inbox_count, proc_ok, err = await _probe_brand_folders(
        drive,
        inbox_folder_id=inbox_id,
        processed_folder_id=processed_id,
    )
    return DriveFoldersUpdateResponse(
        brand_id=brand.id,
        slug=brand.slug,
        name=brand.name,
        inbox_folder_id=brand.drive_inbox_folder_id,
        processed_folder_id=brand.drive_processed_folder_id,
        inbox_reachable=inbox_ok,
        inbox_media_count=inbox_count,
        processed_reachable=proc_ok,
        folder_check_error=err,
    )


def _summary_from_asset_and_captions(
    asset: Asset,
    caps: list[Caption],
) -> SyncedDriveAssetRead:
    fb_text: str | None = None
    ig_text: str | None = None
    bsky_text: str | None = None
    scheduled_for = None
    postiz_post_id: str | None = None
    latest_ver = caps[0].version if caps else None
    preferred_cap: Caption | None = None
    for cap in caps:
        if cap.version != latest_ver:
            continue
        if cap.platform == Platform.FACEBOOK.value and fb_text is None:
            fb_text = cap.text
            preferred_cap = preferred_cap or cap
        elif cap.platform == Platform.INSTAGRAM.value and ig_text is None:
            ig_text = cap.text
            preferred_cap = preferred_cap or cap
        elif cap.platform == Platform.BLUESKY.value and bsky_text is None:
            bsky_text = cap.text
            # Prefer Bluesky schedule/post id when that channel is mapped.
            preferred_cap = cap
    if preferred_cap is not None:
        scheduled_for = preferred_cap.scheduled_for
        postiz_post_id = preferred_cap.postiz_post_id
    return SyncedDriveAssetRead(
        asset_id=asset.id,
        brand_id=asset.brand_id,
        filename=asset.filename,
        drive_file_id=asset.drive_file_id,
        media_type=asset.media_type,
        status=asset.status,
        analysis=asset.analysis,
        caption_facebook=fb_text,
        caption_instagram=ig_text,
        caption_bluesky=bsky_text,
        scheduled_for=scheduled_for,
        postiz_post_id=postiz_post_id,
        error=asset.error,
        updated_at=asset.updated_at,
    )


async def _load_asset_summary(
    session: AsyncSession,
    asset: Asset,
) -> SyncedDriveAssetRead:
    caps = (
        (
            await session.execute(
                select(Caption)
                .where(Caption.asset_id == asset.id)
                .order_by(Caption.version.desc())
            )
        )
        .scalars()
        .all()
    )
    return _summary_from_asset_and_captions(asset, list(caps))


async def _recent_asset_summaries(
    session: AsyncSession,
    *,
    max_items: int,
    status_filter: str | None = None,
    brand_id: uuid.UUID | None = None,
) -> list[SyncedDriveAssetRead]:
    stmt = select(Asset)
    if brand_id is not None:
        stmt = stmt.where(Asset.brand_id == brand_id)
    if status_filter is not None:
        stmt = stmt.where(Asset.status == status_filter)
    stmt = stmt.order_by(Asset.updated_at.desc()).limit(max_items)
    assets = (await session.execute(stmt)).scalars().all()
    return [await _load_asset_summary(session, asset) for asset in assets]


async def _approve_and_submit_pending(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    postiz: PostizClient,
    max_items: int,
    brand_id: uuid.UUID | None = None,
    scheduled_for: datetime | None = None,
) -> tuple[int, int, list[uuid.UUID]]:
    """
    Approve pending_approval assets and submit.

    When scheduled_for is None, submit resolves via channel find-slot /
    resolve_schedule_datetime (no hardcoded +5m offset).
    """
    from app.worker.jobs.submit import submit_approved_asset

    async with session_maker() as session:
        stmt = (
            select(Asset.id)
            .where(Asset.status == AssetStatus.PENDING_APPROVAL.value)
            .order_by(Asset.updated_at.asc())
            .limit(max_items)
        )
        if brand_id is not None:
            stmt = stmt.where(Asset.brand_id == brand_id)
        pending_ids = list((await session.execute(stmt)).scalars().all())

    approved = 0
    submitted = 0
    touched_ids: list[uuid.UUID] = []
    for asset_id in pending_ids:
        async with session_maker() as session:
            await approve_asset(
                session,
                asset_id=asset_id,
                payload=ApproveAssetRequest(scheduled_for=scheduled_for),
                approved_by_user_id=None,
            )
            approved += 1
            touched_ids.append(asset_id)
        if await submit_approved_asset(
            session_maker,
            asset_id=asset_id,
            postiz=postiz,
        ):
            submitted += 1
    return approved, submitted, touched_ids


async def _require_active_brand(
    session_maker: async_sessionmaker[AsyncSession],
    brand_id: uuid.UUID,
) -> Brand:
    async with session_maker() as session:
        brand = (
            await session.execute(select(Brand).where(Brand.id == brand_id))
        ).scalar_one_or_none()
        if brand is None:
            raise NotFoundError(f"Brand '{brand_id}' not found")
        if not brand.is_active:
            raise ValidationDomainError(f"Brand '{brand.slug}' is not active")
        return brand


async def _summaries_for_ids(
    session_maker: async_sessionmaker[AsyncSession],
    asset_ids: list[uuid.UUID],
) -> list[SyncedDriveAssetRead]:
    if not asset_ids:
        return []
    async with session_maker() as session:
        assets = (
            (
                await session.execute(
                    select(Asset)
                    .where(Asset.id.in_(asset_ids))
                    .order_by(Asset.updated_at.desc())
                )
            )
            .scalars()
            .all()
        )
        return [await _load_asset_summary(session, asset) for asset in assets]


async def run_drive_sync_now(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    brand_id: uuid.UUID,
    drive: DriveGateway,
    analyzer: MediaAnalyzer,
    caption_writer: CaptionWriter,
    postiz: PostizClient | None,
    notifier: Notifier | None,
    settings: Settings,
    max_items: int = 5,
) -> DriveSyncNowResponse:
    """
    Brand-scoped Inbox sync: ingest → analyze → caption → schedule/approve.

    auto_schedule: process without defer_publish so find-slot handoff runs once.
    approval_required: leave assets pending for UI approve (slot or manual time).
    """
    brand = await _require_active_brand(session_maker, brand_id)
    use_auto_schedule = brand.automation_mode == "auto_schedule"

    # force=True so docs/manual sync still runs when brands use daily_run_time
    ingested = await run_ingest_cycle(
        session_maker,
        drive=drive,
        brand_id=brand_id,
        force=True,
    )
    active_postiz = postiz if settings.postiz_enabled else None
    processed = await run_process_cycle(
        session_maker,
        drive=drive,
        analyzer=analyzer,
        caption_writer=caption_writer,
        postiz=active_postiz,
        notifier=notifier,
        settings=settings,
        max_items=max_items,
        defer_publish=not use_auto_schedule,
        brand_id=brand_id,
    )

    # approval_required: do not auto-approve; UI chooses slot or manual time.
    async with session_maker() as session:
        summaries = await _recent_asset_summaries(
            session,
            max_items=max_items,
            brand_id=brand_id,
        )

    return DriveSyncNowResponse(
        ingested_count=ingested,
        processed_count=processed,
        approved_count=0,
        submitted_count=0,
        assets=summaries,
    )


async def run_drive_publish_now(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    brand_id: uuid.UUID,
    postiz: PostizClient,
    settings: Settings,
    max_items: int = 5,
) -> DrivePublishNowResponse:
    """Approve leftover pending assets for one brand; submit uses find-slot when no time set."""
    await _require_active_brand(session_maker, brand_id)
    if not settings.postiz_enabled:
        return DrivePublishNowResponse(approved_count=0, submitted_count=0, assets=[])

    approved, submitted, touched_ids = await _approve_and_submit_pending(
        session_maker,
        postiz=postiz,
        max_items=max_items,
        brand_id=brand_id,
        scheduled_for=None,
    )
    summaries = await _summaries_for_ids(session_maker, touched_ids)

    return DrivePublishNowResponse(
        approved_count=approved,
        submitted_count=submitted,
        assets=summaries,
    )
