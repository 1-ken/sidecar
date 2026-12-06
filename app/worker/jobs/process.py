from __future__ import annotations

import tempfile
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.approvals.notifier import ApprovalLinks, Notifier
from app.assets.intent import AssetIntent
from app.assets.models import Asset, Caption, JobEvent
from app.assets.scheduling import resolve_schedule_datetime, resolve_target_post_datetime
from app.assets.state import (
    AssetStatus,
    CaptionStatus,
    EventLevel,
    MediaType,
    Platform,
    assert_transition,
)
from app.assets.validation import validate_captions_for_platforms
from app.brands.models import Brand, BrandChannel
from app.brands.schemas import BrandGuide
from app.core.config import Settings
from app.core.security import create_approval_action_token
from app.integrations.ai import AIIntegrationError, CaptionWriter, MediaAnalyzer
from app.integrations.claude import ClaudeGateway, ClaudeMediaAnalyzer
from app.integrations.drive import DriveError, DriveGateway
from app.integrations.media import (
    MediaProcessingError,
    VideoFrameExtractor,
)
from app.integrations.postiz import (
    BlueskySettings,
    FacebookSettings,
    InstagramSettings,
    PostizClient,
    PostizError,
    PostizMediaRef,
    PostizRateLimitError,
)

logger = structlog.get_logger(__name__)

# Spec §7.2: On post-generation check failure, regenerate up to 2 times (3 total attempts)
MAX_CAPTION_VALIDATION_ATTEMPTS = 3

_USABLE_CAPTION_STATUSES = frozenset(
    {
        CaptionStatus.DRAFT.value,
        CaptionStatus.APPROVED.value,
        CaptionStatus.SUBMITTED.value,
    }
)

# Re-export for existing callers (submit job, tests)
__all__ = [
    "latest_usable_captions_for_platforms",
    "resolve_target_post_datetime",
]


def latest_usable_captions_for_platforms(
    captions: Sequence[Caption],
    active_platforms: set[str],
) -> tuple[int, dict[str, Caption]] | None:
    """
    If every active platform has a non-empty latest caption in draft/approved/submitted,
    return (max_version, latest_by_platform). Captions should be ordered version desc.
    """
    if not active_platforms:
        return None
    latest_by_platform: dict[str, Caption] = {}
    for cap in captions:
        if cap.platform not in latest_by_platform:
            latest_by_platform[cap.platform] = cap
    usable: dict[str, Caption] = {}
    max_version = 0
    for platform in active_platforms:
        cap = latest_by_platform.get(platform)
        if cap is None:
            return None
        if not (cap.text or "").strip():
            return None
        if cap.status not in _USABLE_CAPTION_STATUSES:
            return None
        usable[platform] = cap
        max_version = max(max_version, int(cap.version))
    return max_version, usable


async def claim_next_asset_for_processing(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    brand_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, AssetStatus] | None:
    """
    Claim one ingested (or captioning) asset safely across multiple workers using
    SELECT ... FOR UPDATE SKIP LOCKED (no Redis required).
    """
    async with session_maker() as session:
        stmt = (
            select(Asset)
            .where(
                Asset.status.in_(
                    [
                        AssetStatus.INGESTED.value,
                        AssetStatus.CAPTIONING.value,
                    ]
                )
            )
            .order_by(Asset.created_at.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if brand_id is not None:
            stmt = stmt.where(Asset.brand_id == brand_id)
        asset = (await session.execute(stmt)).scalar_one_or_none()
        if asset is None:
            return None

        if asset.status == AssetStatus.INGESTED.value:
            next_status = assert_transition(asset.status, AssetStatus.ANALYZING)
            asset.status = next_status.value
            asset.error = None
            await session.commit()
            return asset.id, AssetStatus.ANALYZING

        return asset.id, AssetStatus.CAPTIONING


async def _handoff_postiz_drafts(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    asset_id: uuid.UUID,
    version: int,
    postiz: PostizClient,
    notifier: Notifier | None,
    settings: Settings,
) -> bool:
    """
    Create one Postiz draft per active mapped brand channel (`type='draft'`),
    record `postiz_post_id`, transition asset to `submitted`, and notify team.
    """
    async with session_maker() as session:
        asset = (await session.execute(select(Asset).where(Asset.id == asset_id))).scalar_one()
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
        captions = (
            (
                await session.execute(
                    select(Caption).where(
                        Caption.asset_id == asset.id,
                        Caption.version == version,
                    )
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
                    payload={"stage": "postiz_draft_handoff"},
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
            db_asset.error = "Asset missing uploaded Postiz media reference"
            await session.commit()
        return False

    media_ref = PostizMediaRef(
        id=str(asset.postiz_media["id"]),
        path=str(asset.postiz_media["path"]),
    )
    intent = AssetIntent.model_validate(asset.intent or {})
    target_dt = resolve_target_post_datetime(intent)
    caption_by_platform = {c.platform: c for c in captions}

    # Discover exact Instagram identifier ('instagram' vs 'instagram-standalone') if available
    ig_discriminator: str = "instagram"
    try:
        integrations = await postiz.list_integrations()
        by_int_id = {item.id: item.identifier for item in integrations}
    except PostizError:
        by_int_id = {}

    for ch in channels:
        cap = caption_by_platform.get(ch.platform)
        if cap is None:
            continue
        if cap.postiz_post_id:
            # Already created on an earlier partial attempt -> idempotent skip
            continue

        provider_settings: FacebookSettings | InstagramSettings | BlueskySettings
        if ch.platform == Platform.FACEBOOK.value:
            provider_settings = FacebookSettings(
                title=asset.filename if asset.media_type == MediaType.VIDEO.value else None
            )
        elif ch.platform == Platform.BLUESKY.value:
            provider_settings = BlueskySettings()
        else:
            raw_ident = by_int_id.get(ch.postiz_integration_id, ig_discriminator)
            ig_type = "instagram-standalone" if raw_ident == "instagram-standalone" else "instagram"
            provider_settings = InstagramSettings(
                type_discriminator=ig_type,
                post_type="post",
            )

        try:
            created_post_id = await postiz.create_single_platform_post(
                post_type="draft",
                target_date=target_dt,
                integration_id=ch.postiz_integration_id,
                content=cap.text,
                media=[media_ref],
                settings=provider_settings,
            )
        except PostizRateLimitError as exc:
            async with session_maker() as session:
                session.add(
                    JobEvent(
                        kind="postiz.throttled",
                        ref_id=asset_id,
                        level=EventLevel.WARNING.value,
                        message=f"Postiz rate limit throttled draft creation: {exc}",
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
                db_asset.error = f"Postiz draft creation failed ({ch.platform}): {exc}"
                session.add(
                    JobEvent(
                        kind="asset.failed",
                        ref_id=db_asset.id,
                        level=EventLevel.ERROR.value,
                        message=db_asset.error,
                        payload={"platform": ch.platform, "stage": "postiz_draft"},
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
            db_cap.scheduled_for = target_dt
            session.add(
                JobEvent(
                    kind="postiz.draft_created",
                    ref_id=asset_id,
                    level=EventLevel.INFO.value,
                    message=f"Created Postiz {ch.platform} draft '{created_post_id}'",
                    payload={
                        "platform": ch.platform,
                        "postiz_post_id": created_post_id,
                        "integration_id": ch.postiz_integration_id,
                    },
                )
            )
            await session.commit()

    async with session_maker() as session:
        db_asset = (await session.execute(select(Asset).where(Asset.id == asset_id))).scalar_one()
        db_brand = (
            await session.execute(select(Brand).where(Brand.id == db_asset.brand_id))
        ).scalar_one()
        latest_caps = (
            (
                await session.execute(
                    select(Caption)
                    .where(Caption.asset_id == asset_id, Caption.version == version)
                    .order_by(Caption.platform.asc())
                )
            )
            .scalars()
            .all()
        )

        db_asset.status = assert_transition(db_asset.status, AssetStatus.SUBMITTED).value
        db_asset.error = None

        if notifier is not None:
            sent_live = await notifier.send(
                brand=db_brand,
                asset=db_asset,
                captions=latest_caps,
                links=ApprovalLinks(postiz_ui_url=settings.postiz_ui_url),
                mode="postiz_draft",
            )
            session.add(
                JobEvent(
                    kind="notification.sent",
                    ref_id=db_asset.id,
                    level=EventLevel.INFO.value,
                    message=f"Notified team of Postiz drafts for '{db_asset.filename}'",
                    payload={
                        "mode": "postiz_draft",
                        "smtp_delivered": sent_live,
                        "postiz_ui_url": settings.postiz_ui_url,
                    },
                )
            )
        await session.commit()

    return True


async def _notify_sidecar_pending_approval(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    asset_id: uuid.UUID,
    version: int,
    notifier: Notifier | None,
    settings: Settings | None,
    postiz: PostizClient | None = None,
) -> None:
    approve_tok = reject_tok = approve_jti = reject_jti = None
    links: ApprovalLinks | None = None
    if settings is not None:
        approve_tok, approve_jti = create_approval_action_token(
            asset_id=asset_id,
            action="approve",
            secret=settings.jwt_secret.get_secret_value(),
            expires_hours=settings.approval_link_hours,
        )
        reject_tok, reject_jti = create_approval_action_token(
            asset_id=asset_id,
            action="reject",
            secret=settings.jwt_secret.get_secret_value(),
            expires_hours=settings.approval_link_hours,
        )
        base_action_url = (
            f"{settings.app_base_url.rstrip('/')}{settings.api_prefix}/approvals/action"
        )
        links = ApprovalLinks(
            postiz_ui_url=settings.postiz_ui_url,
            approve_url=f"{base_action_url}?token={approve_tok}",
            reject_url=f"{base_action_url}?token={reject_tok}",
        )

    async with session_maker() as session:
        db_asset = (await session.execute(select(Asset).where(Asset.id == asset_id))).scalar_one()
        db_brand = (
            await session.execute(select(Brand).where(Brand.id == db_asset.brand_id))
        ).scalar_one()
        latest_caps = (
            (
                await session.execute(
                    select(Caption)
                    .where(Caption.asset_id == asset_id, Caption.version == version)
                    .order_by(Caption.platform.asc())
                )
            )
            .scalars()
            .all()
        )

        if notifier is not None and settings is not None and links is not None:
            sent_live = await notifier.send(
                brand=db_brand,
                asset=db_asset,
                captions=latest_caps,
                links=links,
                mode="sidecar",
            )
            session.add(
                JobEvent(
                    kind="notification.sent",
                    ref_id=db_asset.id,
                    level=EventLevel.INFO.value,
                    message=f"Sent sidecar approval links for '{db_asset.filename}'",
                    payload={
                        "mode": "sidecar",
                        "smtp_delivered": sent_live,
                        "approve_jti": approve_jti,
                        "reject_jti": reject_jti,
                    },
                )
            )
            await session.commit()

        brand_id = str(db_brand.id)
        filename = db_asset.filename

    if postiz is not None:
        try:
            await postiz.notify_pending_approval(
                brand_id=brand_id,
                asset_id=str(asset_id),
                filename=filename,
            )
        except PostizError as exc:
            logger.warning(
                "postiz_pending_approval_notification_failed",
                asset_id=str(asset_id),
                error=str(exc),
            )


async def _handoff_auto_schedule(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    asset_id: uuid.UUID,
    version: int,
    suggested_post_time: str | None,
    postiz: PostizClient,
) -> bool:
    """Mark captions/asset approved, resolve slot, and submit to Postiz as schedule."""
    from app.worker.jobs.submit import submit_approved_asset

    async with session_maker() as session:
        db_asset = (
            await session.execute(select(Asset).where(Asset.id == asset_id))
        ).scalar_one_or_none()
        if db_asset is None or db_asset.status != AssetStatus.CAPTIONING.value:
            return False

        brand = (
            await session.execute(select(Brand).where(Brand.id == db_asset.brand_id))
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
        if not channels:
            db_asset.status = assert_transition(db_asset.status, AssetStatus.FAILED).value
            db_asset.error = (
                "auto_schedule requires at least one active Postiz channel mapping "
                f"for brand '{brand.slug}'"
            )
            session.add(
                JobEvent(
                    kind="asset.failed",
                    ref_id=db_asset.id,
                    level=EventLevel.ERROR.value,
                    message=db_asset.error,
                    payload={"stage": "auto_schedule"},
                )
            )
            await session.commit()
            return False

        if not db_asset.postiz_media:
            db_asset.status = assert_transition(db_asset.status, AssetStatus.FAILED).value
            db_asset.error = "auto_schedule requires Postiz media upload before scheduling"
            session.add(
                JobEvent(
                    kind="asset.failed",
                    ref_id=db_asset.id,
                    level=EventLevel.ERROR.value,
                    message=db_asset.error,
                    payload={"stage": "auto_schedule"},
                )
            )
            await session.commit()
            return False

        intent = AssetIntent.model_validate(db_asset.intent or {})
        resolution = await resolve_schedule_datetime(
            brand=brand,
            intent=intent,
            suggested_post_time=suggested_post_time,
            postiz=postiz,
            channels=list(channels),
        )

        captions = (
            (
                await session.execute(
                    select(Caption).where(
                        Caption.asset_id == asset_id,
                        Caption.version == version,
                    )
                )
            )
            .scalars()
            .all()
        )
        now_utc = datetime.now(UTC)
        for cap in captions:
            cap.status = CaptionStatus.APPROVED.value
            cap.scheduled_for = resolution.chosen
            cap.error = None

        db_asset.status = assert_transition(db_asset.status, AssetStatus.APPROVED).value
        db_asset.approved_at = now_utc
        db_asset.approved_by = None
        db_asset.error = None
        session.add(
            JobEvent(
                kind="automation.auto_schedule",
                ref_id=db_asset.id,
                level=EventLevel.INFO.value,
                message=f"Auto-approved '{db_asset.filename}' for Postiz schedule",
                payload={
                    "version": version,
                    "chosen": resolution.chosen.isoformat(),
                    "source": resolution.source,
                    "suggested": (
                        resolution.suggested.isoformat() if resolution.suggested else None
                    ),
                    "find_slot": (
                        resolution.find_slot.isoformat() if resolution.find_slot else None
                    ),
                },
            )
        )
        session.add(
            JobEvent(
                kind="schedule.resolved",
                ref_id=db_asset.id,
                level=EventLevel.INFO.value,
                message=f"Resolved schedule for '{db_asset.filename}' via {resolution.source}",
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
        await session.commit()

    return await submit_approved_asset(
        session_maker,
        asset_id=asset_id,
        postiz=postiz,
    )


async def generate_and_store_captions_for_asset(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    asset_id: uuid.UUID,
    caption_writer: CaptionWriter | None = None,
    claude: ClaudeGateway | None = None,
    postiz: PostizClient | None = None,
    notifier: Notifier | None = None,
    settings: Settings | None = None,
    defer_publish: bool = False,
    force_regenerate: bool = False,
) -> bool:
    """
    Generate FB + IG captions using brand guide + structured output,
    enforcing deterministic guardrails with up to 2 regenerations on failure.

    Branching uses brand.automation_mode:
    - postiz_draft: create Postiz drafts
    - auto_schedule: approve + resolve slot + submit schedule
    - approval_required: pending_approval + notify

    When defer_publish=True (OpenAPI sync-now dry-run), always stop at
    pending_approval so a later publish-now can schedule.

    When usable captions already exist for all active platforms and
    force_regenerate is False, skip the caption AI call and resume handoff.
    """
    writer: CaptionWriter | ClaudeGateway | None = caption_writer or claude
    if writer is None:
        raise ValueError("Either caption_writer or claude must be provided")
    writer_provider = getattr(writer, "provider_name", "claude")
    skip_ai_version: int | None = None
    async with session_maker() as session:
        stmt = select(Asset).where(Asset.id == asset_id).with_for_update(skip_locked=True)
        asset = (await session.execute(stmt)).scalar_one_or_none()
        if asset is None or asset.status != AssetStatus.CAPTIONING.value:
            return False
        if not asset.analysis:
            asset.status = assert_transition(asset.status, AssetStatus.FAILED).value
            asset.error = "Cannot generate captions without completed media analysis"
            await session.commit()
            return False

        brand = (
            await session.execute(select(Brand).where(Brand.id == asset.brand_id))
        ).scalar_one()
        automation_mode = (
            "approval_required"
            if defer_publish
            else (brand.automation_mode or "approval_required")
        )
        active_platforms = {
            ch.platform
            for ch in (
                await session.execute(
                    select(BrandChannel).where(
                        BrandChannel.brand_id == brand.id,
                        BrandChannel.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        }
        if not active_platforms:
            # Fall back to classic FB+IG when no channels mapped yet
            active_platforms = {Platform.FACEBOOK.value, Platform.INSTAGRAM.value}
        existing_for_max = (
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

        # Idempotent resume if drafts already generated on a throttled postiz_draft run
        if (
            existing_for_max
            and automation_mode == "postiz_draft"
            and postiz is not None
            and settings is not None
            and any(
                c.postiz_post_id is None and c.status == CaptionStatus.DRAFT.value
                for c in existing_for_max
            )
            and any(c.postiz_post_id is not None for c in existing_for_max)
        ):
            resume_ver = existing_for_max[0].version
            return await _handoff_postiz_drafts(
                session_maker,
                asset_id=asset_id,
                version=resume_ver,
                postiz=postiz,
                notifier=notifier,
                settings=settings,
            )

        if not force_regenerate:
            usable = latest_usable_captions_for_platforms(
                existing_for_max, active_platforms
            )
            if usable is not None:
                skip_ai_version, _ = usable
                session.add(
                    JobEvent(
                        kind="caption.ai_skipped",
                        ref_id=asset.id,
                        level=EventLevel.INFO.value,
                        message=(
                            f"Skipped caption AI for '{asset.filename}'; "
                            f"reusing existing v{skip_ai_version}"
                        ),
                        payload={
                            "version": skip_ai_version,
                            "platforms": sorted(active_platforms),
                            "automation_mode": automation_mode,
                        },
                    )
                )
                await session.commit()

        max_ver_raw = (
            await session.execute(
                select(func.max(Caption.version)).where(Caption.asset_id == asset.id)
            )
        ).scalar_one_or_none()
        next_version = int(max_ver_raw or 0) + 1
        analysis_text = asset.analysis
        filename = asset.filename
        has_postiz_media = asset.postiz_media is not None
        guide = BrandGuide.model_validate(brand.guide)
        intent = AssetIntent.model_validate(asset.intent or {})

    if skip_ai_version is not None:
        use_postiz_draft = (
            automation_mode == "postiz_draft"
            and postiz is not None
            and has_postiz_media
        )
        use_auto_schedule = automation_mode == "auto_schedule"
        if use_auto_schedule:
            if postiz is None:
                async with session_maker() as session:
                    db_asset = (
                        await session.execute(select(Asset).where(Asset.id == asset_id))
                    ).scalar_one()
                    db_asset.status = assert_transition(
                        db_asset.status,
                        AssetStatus.FAILED,
                    ).value
                    db_asset.error = (
                        "auto_schedule requires Postiz client; check POSTIZ_API_KEY "
                        "and Postiz reachability"
                    )
                    await session.commit()
                return False
            return await _handoff_auto_schedule(
                session_maker,
                asset_id=asset_id,
                version=skip_ai_version,
                suggested_post_time=None,
                postiz=postiz,
            )
        if use_postiz_draft and postiz is not None and settings is not None:
            return await _handoff_postiz_drafts(
                session_maker,
                asset_id=asset_id,
                version=skip_ai_version,
                postiz=postiz,
                notifier=notifier,
                settings=settings,
            )
        async with session_maker() as session:
            db_asset = (
                await session.execute(select(Asset).where(Asset.id == asset_id))
            ).scalar_one()
            if db_asset.status == AssetStatus.CAPTIONING.value:
                db_asset.status = assert_transition(
                    db_asset.status,
                    AssetStatus.PENDING_APPROVAL,
                ).value
                db_asset.error = None
                await session.commit()
        await _notify_sidecar_pending_approval(
            session_maker,
            asset_id=asset_id,
            version=skip_ai_version,
            notifier=notifier,
            settings=settings,
            postiz=postiz,
        )
        return True

    violations: list[str] | None = None
    try:
        for attempt in range(1, MAX_CAPTION_VALIDATION_ATTEMPTS + 1):
            gen_result = await writer.generate_captions(
                analysis=analysis_text,
                guide=guide,
                intent=intent,
                violation_feedback=violations,
            )

            async with session_maker() as session:
                session.add(
                    JobEvent(
                        kind=f"{writer_provider}.caption_usage",
                        ref_id=asset_id,
                        level=EventLevel.INFO.value,
                        message=f"{writer_provider.title()} caption call (attempt {attempt}) for '{filename}'",
                        payload={
                            "provider": writer_provider,
                            "attempt": attempt,
                            "version": next_version,
                            "usage": gen_result.usage.to_dict(),
                        },
                    )
                )
                await session.commit()

            caption_texts = {
                Platform.FACEBOOK.value: gen_result.captions.caption_facebook,
                Platform.INSTAGRAM.value: gen_result.captions.caption_instagram,
                Platform.BLUESKY.value: gen_result.captions.caption_bluesky,
            }
            current_violations = validate_captions_for_platforms(
                captions=caption_texts,
                platforms=active_platforms,
                guide=guide,
            )
            if not current_violations:
                use_postiz_draft = (
                    automation_mode == "postiz_draft"
                    and postiz is not None
                    and has_postiz_media
                )
                use_auto_schedule = automation_mode == "auto_schedule"
                async with session_maker() as session:
                    db_asset = (
                        await session.execute(select(Asset).where(Asset.id == asset_id))
                    ).scalar_one()
                    if db_asset.status != AssetStatus.CAPTIONING.value:
                        return False

                    new_captions: list[Caption] = []
                    if Platform.FACEBOOK.value in active_platforms:
                        new_captions.append(
                            Caption(
                                asset_id=db_asset.id,
                                platform=Platform.FACEBOOK.value,
                                text=gen_result.captions.caption_facebook.strip(),
                                version=next_version,
                                status=CaptionStatus.DRAFT.value,
                                attempts=attempt,
                            )
                        )
                    if Platform.INSTAGRAM.value in active_platforms:
                        new_captions.append(
                            Caption(
                                asset_id=db_asset.id,
                                platform=Platform.INSTAGRAM.value,
                                text=gen_result.captions.caption_instagram.strip(),
                                version=next_version,
                                status=CaptionStatus.DRAFT.value,
                                attempts=attempt,
                            )
                        )
                    if Platform.BLUESKY.value in active_platforms:
                        new_captions.append(
                            Caption(
                                asset_id=db_asset.id,
                                platform=Platform.BLUESKY.value,
                                text=gen_result.captions.caption_bluesky.strip(),
                                version=next_version,
                                status=CaptionStatus.DRAFT.value,
                                attempts=attempt,
                            )
                        )
                    session.add_all(new_captions)
                    if not use_postiz_draft and not use_auto_schedule:
                        db_asset.status = assert_transition(
                            db_asset.status,
                            AssetStatus.PENDING_APPROVAL,
                        ).value
                    db_asset.error = None
                    session.add(
                        JobEvent(
                            kind="caption.generated",
                            ref_id=db_asset.id,
                            level=EventLevel.INFO.value,
                            message=(
                                f"Generated validated captions (v{next_version}) for "
                                f"'{db_asset.filename}' platforms={sorted(active_platforms)}"
                            ),
                            payload={
                                "version": next_version,
                                "attempts": attempt,
                                "automation_mode": automation_mode,
                                "platforms": sorted(active_platforms),
                                "suggested_post_time": gen_result.captions.suggested_post_time,
                            },
                        )
                    )
                    await session.commit()

                if use_auto_schedule:
                    if postiz is None:
                        async with session_maker() as session:
                            db_asset = (
                                await session.execute(
                                    select(Asset).where(Asset.id == asset_id)
                                )
                            ).scalar_one()
                            db_asset.status = assert_transition(
                                db_asset.status,
                                AssetStatus.FAILED,
                            ).value
                            db_asset.error = (
                                "auto_schedule requires Postiz client; check POSTIZ_API_KEY "
                                "and Postiz reachability"
                            )
                            session.add(
                                JobEvent(
                                    kind="asset.failed",
                                    ref_id=db_asset.id,
                                    level=EventLevel.ERROR.value,
                                    message=db_asset.error,
                                    payload={"stage": "auto_schedule"},
                                )
                            )
                            await session.commit()
                        return False
                    return await _handoff_auto_schedule(
                        session_maker,
                        asset_id=asset_id,
                        version=next_version,
                        suggested_post_time=gen_result.captions.suggested_post_time,
                        postiz=postiz,
                    )

                if use_postiz_draft and postiz is not None and settings is not None:
                    return await _handoff_postiz_drafts(
                        session_maker,
                        asset_id=asset_id,
                        version=next_version,
                        postiz=postiz,
                        notifier=notifier,
                        settings=settings,
                    )

                await _notify_sidecar_pending_approval(
                    session_maker,
                    asset_id=asset_id,
                    version=next_version,
                    notifier=notifier,
                    settings=settings,
                    postiz=postiz,
                )
                return True

            violations = current_violations
            async with session_maker() as session:
                session.add(
                    JobEvent(
                        kind="caption.validation_failed",
                        ref_id=asset_id,
                        level=EventLevel.WARNING.value,
                        message=f"Caption validation failed on attempt {attempt}",
                        payload={"attempt": attempt, "violations": current_violations},
                    )
                )
                await session.commit()

        joined_errors = "; ".join(violations or ["Unknown caption validation failure"])
        async with session_maker() as session:
            db_asset = (
                await session.execute(select(Asset).where(Asset.id == asset_id))
            ).scalar_one()
            db_asset.status = assert_transition(db_asset.status, AssetStatus.FAILED).value
            db_asset.error = f"Caption validation failed after {MAX_CAPTION_VALIDATION_ATTEMPTS} attempts: {joined_errors}"
            session.add(
                JobEvent(
                    kind="asset.failed",
                    ref_id=db_asset.id,
                    level=EventLevel.ERROR.value,
                    message=db_asset.error,
                    payload={"stage": "captioning", "violations": violations or []},
                )
            )
            await session.commit()
        return False

    except (AIIntegrationError, Exception) as exc:
        await logger.aerror(
            "asset_captioning_failed",
            asset_id=str(asset_id),
            error=str(exc),
        )
        async with session_maker() as session:
            db_asset = (
                await session.execute(select(Asset).where(Asset.id == asset_id))
            ).scalar_one()
            if db_asset.status != AssetStatus.FAILED.value:
                db_asset.status = assert_transition(db_asset.status, AssetStatus.FAILED).value
            db_asset.error = str(exc)
            session.add(
                JobEvent(
                    kind="asset.failed",
                    ref_id=db_asset.id,
                    level=EventLevel.ERROR.value,
                    message=f"Asset captioning failed: {exc}",
                    payload={"stage": "captioning"},
                )
            )
            await session.commit()
        return False


async def process_claimed_asset(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    asset_id: uuid.UUID,
    claimed_stage: AssetStatus,
    drive: DriveGateway,
    analyzer: MediaAnalyzer | None = None,
    caption_writer: CaptionWriter | None = None,
    claude: ClaudeGateway | None = None,
    postiz: PostizClient | None = None,
    notifier: Notifier | None = None,
    settings: Settings | None = None,
    frame_extractor: VideoFrameExtractor | None = None,
    defer_publish: bool = False,
) -> None:
    """Run analysis + Postiz media upload + Drive move, followed by captioning & handoff."""
    active_analyzer: MediaAnalyzer | None = analyzer
    if active_analyzer is None and claude is not None:
        active_analyzer = ClaudeMediaAnalyzer(claude, frame_extractor=frame_extractor)
    if active_analyzer is None:
        raise ValueError("Either analyzer or claude must be provided")

    if claimed_stage == AssetStatus.ANALYZING or (postiz is not None):
        async with session_maker() as session:
            asset = (await session.execute(select(Asset).where(Asset.id == asset_id))).scalar_one()
            brand = (
                await session.execute(select(Brand).where(Brand.id == asset.brand_id))
            ).scalar_one()

        needs_analysis = not asset.analysis
        needs_upload = postiz is not None and asset.postiz_media is None

        if claimed_stage == AssetStatus.ANALYZING or needs_analysis or needs_upload:
            try:
                with tempfile.TemporaryDirectory(prefix="sidecar_media_") as tmp_dir:
                    suffix = Path(asset.filename).suffix or ".bin"
                    local_media_path = Path(tmp_dir) / f"source{suffix}"

                    if needs_analysis or needs_upload:
                        await drive.download_to_path(
                            asset.drive_file_id,
                            local_media_path,
                            max_bytes=brand.max_media_bytes,
                        )

                    if needs_analysis:
                        media_kind: Literal["image", "video"] = (
                            "video" if asset.media_type == MediaType.VIDEO.value else "image"
                        )
                        result = await active_analyzer.analyze(
                            local_media_path,
                            mime_type=asset.mime_type,
                            media_type=media_kind,
                        )
                        analyzer_provider = getattr(active_analyzer, "provider_name", "ai")

                        async with session_maker() as session:
                            db_asset = (
                                await session.execute(select(Asset).where(Asset.id == asset_id))
                            ).scalar_one()
                            db_asset.analysis = result.summary
                            session.add(
                                JobEvent(
                                    kind="asset.analyzed",
                                    ref_id=db_asset.id,
                                    level=EventLevel.INFO.value,
                                    message=f"Completed {analyzer_provider} media analysis for '{db_asset.filename}'",
                                    payload={
                                        "provider": analyzer_provider,
                                        "usage": result.usage.to_dict(),
                                    },
                                )
                            )
                            await session.commit()

                    if needs_upload and postiz is not None:
                        uploaded = await postiz.upload_file(
                            local_media_path,
                            filename=asset.filename,
                            mime_type=asset.mime_type,
                        )
                        media_json = {
                            "id": uploaded.id,
                            "path": uploaded.path,
                            "name": uploaded.name or asset.filename,
                        }
                        async with session_maker() as session:
                            db_asset = (
                                await session.execute(select(Asset).where(Asset.id == asset_id))
                            ).scalar_one()
                            db_asset.postiz_media = media_json
                            session.add(
                                JobEvent(
                                    kind="postiz.media_uploaded",
                                    ref_id=db_asset.id,
                                    level=EventLevel.INFO.value,
                                    message=f"Uploaded '{db_asset.filename}' to Postiz media library",
                                    payload=media_json,
                                )
                            )
                            await session.commit()

                    if claimed_stage == AssetStatus.ANALYZING:
                        await drive.move_file(
                            asset.drive_file_id,
                            from_folder_id=brand.drive_inbox_folder_id,
                            to_folder_id=brand.drive_processed_folder_id,
                        )

                        async with session_maker() as session:
                            db_asset = (
                                await session.execute(select(Asset).where(Asset.id == asset_id))
                            ).scalar_one()
                            if db_asset.status == AssetStatus.ANALYZING.value:
                                db_asset.status = assert_transition(
                                    db_asset.status,
                                    AssetStatus.CAPTIONING,
                                ).value
                            session.add(
                                JobEvent(
                                    kind="drive.moved_to_processed",
                                    ref_id=db_asset.id,
                                    level=EventLevel.INFO.value,
                                    message=f"Moved '{db_asset.filename}' to Drive Processed folder",
                                    payload={
                                        "drive_file_id": db_asset.drive_file_id,
                                        "processed_folder_id": brand.drive_processed_folder_id,
                                    },
                                )
                            )
                            await session.commit()

            except (
                DriveError,
                AIIntegrationError,
                MediaProcessingError,
                PostizError,
                Exception,
            ) as exc:
                await logger.aerror(
                    "asset_analysis_or_upload_failed",
                    asset_id=str(asset_id),
                    error=str(exc),
                )
                async with session_maker() as session:
                    db_asset = (
                        await session.execute(select(Asset).where(Asset.id == asset_id))
                    ).scalar_one()
                    db_asset.status = assert_transition(
                        db_asset.status,
                        AssetStatus.FAILED,
                    ).value
                    db_asset.error = str(exc)
                    session.add(
                        JobEvent(
                            kind="asset.failed",
                            ref_id=db_asset.id,
                            level=EventLevel.ERROR.value,
                            message=f"Asset processing failed during analysis/upload: {exc}",
                            payload={"stage": "analyzing_or_upload"},
                        )
                    )
                    await session.commit()
                return

    await generate_and_store_captions_for_asset(
        session_maker,
        asset_id=asset_id,
        caption_writer=caption_writer,
        claude=claude,
        postiz=postiz,
        notifier=notifier,
        settings=settings,
        defer_publish=defer_publish,
    )


async def run_process_cycle(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    drive: DriveGateway,
    analyzer: MediaAnalyzer | None = None,
    caption_writer: CaptionWriter | None = None,
    claude: ClaudeGateway | None = None,
    postiz: PostizClient | None = None,
    notifier: Notifier | None = None,
    settings: Settings | None = None,
    frame_extractor: VideoFrameExtractor | None = None,
    max_items: int = 10,
    defer_publish: bool = False,
    brand_id: uuid.UUID | None = None,
) -> int:
    """Claim and process up to max_items ingested or captioning assets."""
    processed = 0
    for _ in range(max_items):
        claimed = await claim_next_asset_for_processing(
            session_maker,
            brand_id=brand_id,
        )
        if claimed is None:
            break
        claimed_id, claimed_stage = claimed
        await process_claimed_asset(
            session_maker,
            asset_id=claimed_id,
            claimed_stage=claimed_stage,
            drive=drive,
            analyzer=analyzer,
            caption_writer=caption_writer,
            claude=claude,
            postiz=postiz,
            notifier=notifier,
            settings=settings,
            defer_publish=defer_publish,
            frame_extractor=frame_extractor,
        )
        processed += 1
    return processed
