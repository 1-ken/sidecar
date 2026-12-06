from __future__ import annotations

import uuid
from datetime import UTC, datetime

import structlog
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.assets.intent import AssetIntent
from app.assets.models import Asset, Caption, JobEvent
from app.assets.scheduling import resolve_schedule_datetime
from app.assets.state import (
    AssetStatus,
    CaptionStatus,
    EventLevel,
    MediaType,
    Platform,
    assert_transition,
)
from app.brands.models import Brand, BrandChannel
from app.integrations.postiz import (
    BlueskySettings,
    FacebookSettings,
    InstagramSettings,
    PostizClient,
    PostizError,
    PostizMediaRef,
    PostizPostType,
    PostizRateLimitError,
)

logger = structlog.get_logger(__name__)


def _advisory_lock_key(asset_id: uuid.UUID) -> int:
    # Signed 64-bit positive integer for pg_try_advisory_xact_lock / pg_try_advisory_lock
    return asset_id.int & 0x7FFF_FFFF_FFFF_FFFF


async def submit_approved_asset(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    asset_id: uuid.UUID,
    postiz: PostizClient,
) -> bool:
    """
    Submit an `approved` asset's captions to Postiz (`schedule` or `now`).
    Uses a PostgreSQL session advisory lock so concurrent worker ticks and API
    background tasks never submit the same asset simultaneously.
    """
    lock_key = _advisory_lock_key(asset_id)
    async with session_maker() as lock_session:
        acquired = bool(
            (
                await lock_session.execute(
                    text("SELECT pg_try_advisory_lock(:key)"),
                    {"key": lock_key},
                )
            ).scalar_one()
        )
        if not acquired:
            return False

        try:
            return await _submit_under_lock(
                session_maker,
                asset_id=asset_id,
                postiz=postiz,
            )
        finally:
            await lock_session.execute(
                text("SELECT pg_advisory_unlock(:key)"),
                {"key": lock_key},
            )


async def _submit_under_lock(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    asset_id: uuid.UUID,
    postiz: PostizClient,
) -> bool:
    async with session_maker() as session:
        asset = (
            await session.execute(select(Asset).where(Asset.id == asset_id))
        ).scalar_one_or_none()
        if asset is None or asset.status != AssetStatus.APPROVED.value:
            return False

        brand = (
            await session.execute(select(Brand).where(Brand.id == asset.brand_id))
        ).scalar_one()
        channels = (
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
        all_captions = (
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

    if not channels:
        async with session_maker() as session:
            db_asset = (
                await session.execute(select(Asset).where(Asset.id == asset_id))
            ).scalar_one()
            db_asset.status = assert_transition(db_asset.status, AssetStatus.FAILED).value
            db_asset.error = f"No active Postiz channels mapped for brand '{brand.slug}'"
            session.add(
                JobEvent(
                    kind="asset.failed",
                    ref_id=db_asset.id,
                    level=EventLevel.ERROR.value,
                    message=db_asset.error,
                    payload={"stage": "submit"},
                )
            )
            await session.commit()
        return False

    if not asset.postiz_media or "id" not in asset.postiz_media or "path" not in asset.postiz_media:
        async with session_maker() as session:
            db_asset = (
                await session.execute(select(Asset).where(Asset.id == asset_id))
            ).scalar_one()
            db_asset.status = assert_transition(db_asset.status, AssetStatus.FAILED).value
            db_asset.error = "Cannot submit approved asset without uploaded Postiz media"
            session.add(
                JobEvent(
                    kind="asset.failed",
                    ref_id=db_asset.id,
                    level=EventLevel.ERROR.value,
                    message=db_asset.error,
                    payload={"stage": "submit"},
                )
            )
            await session.commit()
        return False

    latest_by_platform: dict[str, Caption] = {}
    for cap in all_captions:
        if cap.platform not in latest_by_platform:
            latest_by_platform[cap.platform] = cap

    media_ref = PostizMediaRef(
        id=str(asset.postiz_media["id"]),
        path=str(asset.postiz_media["path"]),
    )

    try:
        integrations = await postiz.list_integrations()
        by_int_id = {item.id: item.identifier for item in integrations}
    except PostizError:
        by_int_id = {}

    now_utc = datetime.now(UTC)
    intent = AssetIntent.model_validate(asset.intent or {})

    # Resolve a shared schedule once when captions lack scheduled_for
    shared_target: datetime | None = None
    any_needs_resolve = False
    for ch in channels:
        maybe = latest_by_platform.get(ch.platform)
        if maybe is None or maybe.postiz_post_id:
            continue
        scheduled = maybe.scheduled_for
        if scheduled is None or scheduled <= now_utc:
            any_needs_resolve = True
            break
    if any_needs_resolve:
        resolution = await resolve_schedule_datetime(
            brand=brand,
            intent=intent,
            postiz=postiz,
            channels=list(channels),
        )
        shared_target = resolution.chosen
        async with session_maker() as session:
            session.add(
                JobEvent(
                    kind="schedule.resolved",
                    ref_id=asset_id,
                    level=EventLevel.INFO.value,
                    message=f"Resolved schedule via {resolution.source}",
                    payload={
                        "source": resolution.source,
                        "chosen": resolution.chosen.isoformat(),
                        "suggested": (
                            resolution.suggested.isoformat() if resolution.suggested else None
                        ),
                        "find_slot": (
                            resolution.find_slot.isoformat() if resolution.find_slot else None
                        ),
                    },
                )
            )
            for ch in channels:
                maybe_cap = latest_by_platform.get(ch.platform)
                if maybe_cap is None or maybe_cap.postiz_post_id:
                    continue
                if maybe_cap.scheduled_for is None or maybe_cap.scheduled_for <= now_utc:
                    db_cap = (
                        await session.execute(select(Caption).where(Caption.id == maybe_cap.id))
                    ).scalar_one()
                    db_cap.scheduled_for = resolution.chosen
                    maybe_cap.scheduled_for = resolution.chosen
            await session.commit()

    for ch in channels:
        maybe_cap = latest_by_platform.get(ch.platform)
        if maybe_cap is None:
            continue
        cap = maybe_cap
        if cap.postiz_post_id:
            # Already submitted on an earlier run -> idempotent skip
            continue

        if cap.scheduled_for is not None and cap.scheduled_for > now_utc:
            post_type: PostizPostType = "schedule"
            target_dt = cap.scheduled_for
        elif shared_target is not None and shared_target > now_utc:
            post_type = "schedule"
            target_dt = shared_target
        elif shared_target is not None:
            post_type = "now"
            target_dt = now_utc
        else:
            post_type = "now"
            target_dt = now_utc

        provider_settings: FacebookSettings | InstagramSettings | BlueskySettings
        if ch.platform == Platform.FACEBOOK.value:
            provider_settings = FacebookSettings(
                title=asset.filename if asset.media_type == MediaType.VIDEO.value else None
            )
        elif ch.platform == Platform.BLUESKY.value:
            provider_settings = BlueskySettings()
        else:
            raw_ident = by_int_id.get(ch.postiz_integration_id, "instagram")
            ig_type = "instagram-standalone" if raw_ident == "instagram-standalone" else "instagram"
            provider_settings = InstagramSettings(
                type_discriminator=ig_type,
                post_type="post",
            )

        async with session_maker() as session:
            db_cap = (
                await session.execute(select(Caption).where(Caption.id == cap.id))
            ).scalar_one()
            db_cap.attempts += 1
            await session.commit()

        try:
            created_post_id = await postiz.create_single_platform_post(
                post_type=post_type,
                target_date=target_dt,
                integration_id=ch.postiz_integration_id,
                content=cap.text,
                media=[media_ref],
                settings=provider_settings,
                max_attempts=3,
            )
        except PostizRateLimitError as exc:
            async with session_maker() as session:
                session.add(
                    JobEvent(
                        kind="postiz.throttled",
                        ref_id=asset_id,
                        level=EventLevel.WARNING.value,
                        message=f"Postiz rate limit throttled post submission: {exc}",
                        payload={
                            "platform": ch.platform,
                            "retry_after_seconds": exc.retry_after_seconds,
                            "source": exc.source,
                        },
                    )
                )
                await session.commit()
            return False
        except PostizError as exc:
            await logger.aerror(
                "postiz_submit_failed",
                asset_id=str(asset_id),
                platform=ch.platform,
                error=str(exc),
            )
            async with session_maker() as session:
                db_asset = (
                    await session.execute(select(Asset).where(Asset.id == asset_id))
                ).scalar_one()
                db_cap = (
                    await session.execute(select(Caption).where(Caption.id == cap.id))
                ).scalar_one()
                db_cap.status = CaptionStatus.FAILED.value
                db_cap.error = str(exc)
                db_asset.status = assert_transition(db_asset.status, AssetStatus.FAILED).value
                db_asset.error = f"Postiz submission failed ({ch.platform}): {exc}"
                session.add(
                    JobEvent(
                        kind="asset.failed",
                        ref_id=db_asset.id,
                        level=EventLevel.ERROR.value,
                        message=db_asset.error,
                        payload={"stage": "submit", "platform": ch.platform},
                    )
                )
                await session.commit()
            return False

        async with session_maker() as session:
            db_cap = (
                await session.execute(select(Caption).where(Caption.id == cap.id))
            ).scalar_one()
            db_cap.postiz_post_id = created_post_id
            db_cap.status = CaptionStatus.SUBMITTED.value
            db_cap.scheduled_for = target_dt if post_type == "schedule" else None
            db_cap.error = None
            session.add(
                JobEvent(
                    kind="postiz.post_submitted",
                    ref_id=asset_id,
                    level=EventLevel.INFO.value,
                    message=f"Submitted {ch.platform} post '{created_post_id}' (type={post_type})",
                    payload={
                        "platform": ch.platform,
                        "postiz_post_id": created_post_id,
                        "type": post_type,
                        "target_date": target_dt.isoformat(),
                    },
                )
            )
            await session.commit()

    async with session_maker() as session:
        db_asset = (await session.execute(select(Asset).where(Asset.id == asset_id))).scalar_one()
        db_asset.status = assert_transition(db_asset.status, AssetStatus.SUBMITTED).value
        db_asset.error = None
        session.add(
            JobEvent(
                kind="asset.submitted",
                ref_id=db_asset.id,
                level=EventLevel.INFO.value,
                message=f"All channels submitted to Postiz for '{db_asset.filename}'",
                payload={"asset_id": str(db_asset.id)},
            )
        )
        await session.commit()
    return True


async def run_submit_cycle(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    postiz: PostizClient,
    max_items: int = 10,
) -> int:
    """Poll `approved` assets using SELECT ... FOR UPDATE SKIP LOCKED and submit to Postiz."""
    async with session_maker() as session:
        ids = list(
            (
                await session.execute(
                    select(Asset.id)
                    .where(Asset.status == AssetStatus.APPROVED.value)
                    .order_by(Asset.approved_at.asc().nullsfirst(), Asset.created_at.asc())
                    .limit(max_items)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )

    submitted_count = 0
    for asset_id in ids:
        ok = await submit_approved_asset(
            session_maker,
            asset_id=asset_id,
            postiz=postiz,
        )
        if ok:
            submitted_count += 1
    return submitted_count
