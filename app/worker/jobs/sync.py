from __future__ import annotations

from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.assets.models import Asset, Caption, JobEvent
from app.assets.state import AssetStatus, CaptionStatus, EventLevel, assert_transition
from app.integrations.postiz import PostizClient, PostizError

logger = structlog.get_logger(__name__)


async def run_sync_cycle(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    postiz: PostizClient,
) -> int:
    """
    Poll Postiz `GET /posts` for `submitted` captions and record published / error
    outcomes idempotently in `captions` and `job_events` (Spec §10 & §13 M7).
    """
    async with session_maker() as session:
        submitted_captions = list(
            (
                await session.execute(
                    select(Caption).where(
                        Caption.status == CaptionStatus.SUBMITTED.value,
                        Caption.postiz_post_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        if not submitted_captions:
            return 0

        asset_ids = list({cap.asset_id for cap in submitted_captions})
        prior_sync_events = list(
            (
                await session.execute(
                    select(JobEvent).where(
                        JobEvent.ref_id.in_(asset_ids),
                        JobEvent.kind.in_(["postiz.sync_published", "postiz.sync_missing"]),
                    )
                )
            )
            .scalars()
            .all()
        )

    already_published_post_ids = {
        str(ev.payload.get("postiz_post_id"))
        for ev in prior_sync_events
        if ev.kind == "postiz.sync_published" and ev.payload.get("postiz_post_id")
    }
    already_missing_post_ids = {
        str(ev.payload.get("postiz_post_id"))
        for ev in prior_sync_events
        if ev.kind == "postiz.sync_missing" and ev.payload.get("postiz_post_id")
    }

    pending_sync = [
        cap
        for cap in submitted_captions
        if cap.postiz_post_id and cap.postiz_post_id not in already_published_post_ids
    ]
    if not pending_sync:
        return 0

    now_utc = datetime.now(UTC)
    anchor_dates = [cap.scheduled_for or cap.created_at for cap in pending_sync]
    start_window = min([now_utc, *anchor_dates]) - timedelta(days=14)
    end_window = max([now_utc, *anchor_dates]) + timedelta(days=90)

    try:
        remote_posts = await postiz.list_posts(
            start_date=start_window,
            end_date=end_window,
        )
    except PostizError as exc:
        await logger.awarning("postiz_sync_poll_failed", error=str(exc))
        return 0

    remote_by_id = {post.id: post for post in remote_posts}
    updates_recorded = 0

    async with session_maker() as session:
        for tracked in pending_sync:
            post_id = tracked.postiz_post_id
            if not post_id:
                continue

            remote = remote_by_id.get(post_id)
            if remote is None:
                if post_id not in already_missing_post_ids:
                    session.add(
                        JobEvent(
                            kind="postiz.sync_missing",
                            ref_id=tracked.asset_id,
                            level=EventLevel.WARNING.value,
                            message=f"Postiz post '{post_id}' ({tracked.platform}) not found in sync window (deleted or moved)",
                            payload={
                                "platform": tracked.platform,
                                "postiz_post_id": post_id,
                            },
                        )
                    )
                    updates_recorded += 1
                continue

            state_upper = remote.state.upper()
            db_cap = (
                await session.execute(select(Caption).where(Caption.id == tracked.id))
            ).scalar_one()

            if state_upper == "PUBLISHED":
                session.add(
                    JobEvent(
                        kind="postiz.sync_published",
                        ref_id=db_cap.asset_id,
                        level=EventLevel.INFO.value,
                        message=f"Postiz published {db_cap.platform} post '{post_id}'",
                        payload={
                            "platform": db_cap.platform,
                            "postiz_post_id": post_id,
                            "release_url": remote.releaseURL,
                            "release_id": remote.releaseId,
                            "published_at": remote.publishDate.isoformat(),
                        },
                    )
                )
                updates_recorded += 1
            elif state_upper == "ERROR":
                err_msg = remote.error or "Postiz reported publish ERROR state"
                db_cap.status = CaptionStatus.FAILED.value
                db_cap.error = err_msg

                db_asset = (
                    await session.execute(select(Asset).where(Asset.id == db_cap.asset_id))
                ).scalar_one()
                if db_asset.status == AssetStatus.SUBMITTED.value:
                    db_asset.status = assert_transition(
                        db_asset.status,
                        AssetStatus.FAILED,
                    ).value
                    db_asset.error = (
                        f"Downstream Postiz publish failed ({db_cap.platform}): {err_msg}"
                    )

                session.add(
                    JobEvent(
                        kind="postiz.sync_failed",
                        ref_id=db_cap.asset_id,
                        level=EventLevel.ERROR.value,
                        message=f"Postiz failed publishing {db_cap.platform} post '{post_id}': {err_msg}",
                        payload={
                            "platform": db_cap.platform,
                            "postiz_post_id": post_id,
                            "error": err_msg,
                        },
                    )
                )
                updates_recorded += 1
            elif state_upper in ("DRAFT", "QUEUE"):
                # Keep scheduled_for aligned if rescheduled inside Postiz UI
                if db_cap.scheduled_for != remote.publishDate:
                    db_cap.scheduled_for = remote.publishDate

        if updates_recorded > 0:
            await session.commit()
        else:
            await session.commit()

    return updates_recorded
