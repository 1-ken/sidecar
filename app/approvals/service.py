from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.approvals.schemas import (
    ApprovalActionResponse,
    ApproveAssetRequest,
    CaptionEditRequest,
    RejectAssetRequest,
)
from app.assets.models import Asset, Caption, JobEvent
from app.assets.schemas import CaptionRead
from app.assets.service import get_asset_or_404
from app.assets.state import (
    AssetStatus,
    CaptionStatus,
    EventLevel,
    Platform,
    assert_transition,
)
from app.assets.validation import (
    BLUESKY_MAX_CHARS,
    FACEBOOK_MAX_CHARS,
    INSTAGRAM_MAX_CHARS,
)
from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError, ValidationDomainError
from app.core.security import decode_approval_action_token


def _latest_captions_by_platform(captions: list[Caption]) -> dict[str, Caption]:
    ordered = sorted(captions, key=lambda c: c.version, reverse=True)
    latest: dict[str, Caption] = {}
    for cap in ordered:
        if cap.platform not in latest:
            latest[cap.platform] = cap
    return latest


def _validate_edited_length(platform: Platform, text: str) -> str:
    stripped = text.strip()
    if not stripped:
        raise ValidationDomainError(f"{platform.value} caption must not be empty")
    if platform == Platform.FACEBOOK:
        max_len = FACEBOOK_MAX_CHARS
    elif platform == Platform.BLUESKY:
        max_len = BLUESKY_MAX_CHARS
    else:
        max_len = INSTAGRAM_MAX_CHARS
    if len(stripped) > max_len:
        raise ValidationDomainError(
            f"{platform.value} caption length ({len(stripped)}) exceeds maximum {max_len}"
        )
    return stripped


async def edit_pending_caption(
    session: AsyncSession,
    *,
    asset_id: uuid.UUID,
    platform: Platform,
    payload: CaptionEditRequest,
) -> CaptionRead:
    """Edit caption text; strictly permitted only while asset is in `pending_approval`."""
    asset = await get_asset_or_404(session, asset_id)
    if asset.status != AssetStatus.PENDING_APPROVAL.value:
        raise ConflictError(
            f"Captions can only be edited while asset is 'pending_approval' (current: '{asset.status}')"
        )

    cleaned_text = _validate_edited_length(platform, payload.text)
    latest = _latest_captions_by_platform(asset.captions).get(platform.value)
    if latest is None:
        raise NotFoundError(
            f"No caption found for platform '{platform.value}' on asset '{asset_id}'"
        )

    latest.text = cleaned_text
    session.add(
        JobEvent(
            kind="caption.edited",
            ref_id=asset.id,
            level=EventLevel.INFO.value,
            message=f"Edited {platform.value} caption (v{latest.version}) on '{asset.filename}'",
            payload={"platform": platform.value, "version": latest.version},
        )
    )
    await session.commit()
    await session.refresh(latest)
    return CaptionRead.model_validate(latest)


async def approve_asset(
    session: AsyncSession,
    *,
    asset_id: uuid.UUID,
    payload: ApproveAssetRequest,
    approved_by_user_id: uuid.UUID | None,
) -> Asset:
    """Approve a `pending_approval` asset (optionally updating captions and `scheduled_for`)."""
    if payload.scheduled_for is None and not payload.use_channel_timeslot:
        raise ValidationDomainError(
            "Provide scheduled_for for a manual time, or set use_channel_timeslot=true"
        )

    asset = await get_asset_or_404(session, asset_id)
    asset.status = assert_transition(asset.status, AssetStatus.APPROVED).value
    asset.approved_by = approved_by_user_id
    asset.approved_at = datetime.now(UTC)
    asset.error = None

    latest_map = _latest_captions_by_platform(asset.captions)
    if payload.captions:
        for platform_enum, new_text in payload.captions.items():
            cleaned = _validate_edited_length(platform_enum, new_text)
            target_cap = latest_map.get(platform_enum.value)
            if target_cap is not None:
                target_cap.text = cleaned

    for cap in latest_map.values():
        cap.status = CaptionStatus.APPROVED.value
        cap.error = None
        if payload.scheduled_for is not None:
            cap.scheduled_for = payload.scheduled_for
        elif payload.use_channel_timeslot:
            # Clear any stale time so submit resolves via find-slot.
            cap.scheduled_for = None

    session.add(
        JobEvent(
            kind="asset.approved",
            ref_id=asset.id,
            level=EventLevel.INFO.value,
            message=f"Approved asset '{asset.filename}' for Postiz submission",
            payload={
                "approved_by": str(approved_by_user_id) if approved_by_user_id else "signed_link",
                "scheduled_for": (
                    payload.scheduled_for.isoformat() if payload.scheduled_for else None
                ),
                "use_channel_timeslot": payload.use_channel_timeslot
                and payload.scheduled_for is None,
            },
        )
    )
    await session.commit()
    await session.refresh(asset)
    return asset


async def reject_asset(
    session: AsyncSession,
    *,
    asset_id: uuid.UUID,
    payload: RejectAssetRequest,
    rejected_by_user_id: uuid.UUID | None,
) -> Asset:
    """Reject a `pending_approval` asset with a reason."""
    asset = await get_asset_or_404(session, asset_id)
    asset.status = assert_transition(asset.status, AssetStatus.REJECTED).value
    asset.error = payload.reason.strip()

    session.add(
        JobEvent(
            kind="asset.rejected",
            ref_id=asset.id,
            level=EventLevel.INFO.value,
            message=f"Rejected asset '{asset.filename}': {asset.error}",
            payload={
                "reason": asset.error,
                "rejected_by": str(rejected_by_user_id) if rejected_by_user_id else "signed_link",
            },
        )
    )
    await session.commit()
    await session.refresh(asset)
    return asset


async def consume_signed_approval_link(
    session: AsyncSession,
    *,
    token: str,
    settings: Settings,
    reason: str | None = None,
    scheduled_for: datetime | None = None,
) -> ApprovalActionResponse:
    """
    Validate and consume a single-use expiring signed Approve/Reject link token.
    """
    claims = decode_approval_action_token(
        token=token,
        secret=settings.jwt_secret.get_secret_value(),
    )

    # Check single-use JTI in job_events for this asset
    prior_events = (
        (
            await session.execute(
                select(JobEvent).where(
                    JobEvent.ref_id == claims.asset_id,
                    JobEvent.kind == "approval_link.used",
                )
            )
        )
        .scalars()
        .all()
    )
    if any(ev.payload.get("jti") == claims.jti for ev in prior_events):
        raise ConflictError("This approval link has already been used")

    asset = await get_asset_or_404(session, claims.asset_id)
    if asset.status != AssetStatus.PENDING_APPROVAL.value:
        raise ConflictError(
            f"Asset is already '{asset.status}' and can no longer be actioned via link"
        )

    session.add(
        JobEvent(
            kind="approval_link.used",
            ref_id=asset.id,
            level=EventLevel.INFO.value,
            message=f"Consumed single-use '{claims.action}' link",
            payload={"jti": claims.jti, "action": claims.action},
        )
    )

    if claims.action == "approve":
        updated = await approve_asset(
            session,
            asset_id=asset.id,
            payload=ApproveAssetRequest(scheduled_for=scheduled_for),
            approved_by_user_id=None,
        )
        return ApprovalActionResponse(
            asset_id=updated.id,
            action="approve",
            status=AssetStatus(updated.status),
            message="Asset approved and queued for Postiz submission",
        )

    rejected = await reject_asset(
        session,
        asset_id=asset.id,
        payload=RejectAssetRequest(reason=reason or "Rejected via email approval link"),
        rejected_by_user_id=None,
    )
    return ApprovalActionResponse(
        asset_id=rejected.id,
        action="reject",
        status=AssetStatus(rejected.status),
        message="Asset rejected",
    )


async def retry_failed_asset(
    session: AsyncSession,
    *,
    asset_id: uuid.UUID,
) -> tuple[Asset, str]:
    """
    Resume a `failed` asset from the exact stage that failed without duplicating
    prior completed work (Claude analysis, Postiz upload, or submitted channels).
    Returns (asset, target_job) where target_job is 'submit' or 'process'.
    """
    asset = await get_asset_or_404(session, asset_id)
    if asset.status != AssetStatus.FAILED.value:
        raise ConflictError(
            f"Only 'failed' assets can be retried (current status: '{asset.status}')"
        )

    latest_map = _latest_captions_by_platform(asset.captions)
    was_approved = asset.approved_at is not None or any(
        cap.status in (CaptionStatus.APPROVED.value, CaptionStatus.SUBMITTED.value)
        for cap in latest_map.values()
    )

    if was_approved and asset.postiz_media is not None and latest_map:
        for cap in latest_map.values():
            if not cap.postiz_post_id:
                cap.status = CaptionStatus.APPROVED.value
                cap.error = None
        asset.status = assert_transition(asset.status, AssetStatus.APPROVED).value
        asset.error = None
        target_job = "submit"
    elif asset.analysis and asset.postiz_media is not None:
        for cap in latest_map.values():
            if cap.status == CaptionStatus.FAILED.value and not cap.postiz_post_id:
                cap.status = CaptionStatus.DRAFT.value
                cap.error = None
        asset.status = assert_transition(asset.status, AssetStatus.CAPTIONING).value
        asset.error = None
        target_job = "process"
    else:
        asset.status = assert_transition(asset.status, AssetStatus.INGESTED).value
        asset.error = None
        target_job = "process"

    session.add(
        JobEvent(
            kind="asset.retry_requested",
            ref_id=asset.id,
            level=EventLevel.INFO.value,
            message=f"Retrying failed asset '{asset.filename}' via '{target_job}' job",
            payload={"target_status": asset.status, "target_job": target_job},
        )
    )
    await session.commit()
    await session.refresh(asset)
    return asset, target_job
