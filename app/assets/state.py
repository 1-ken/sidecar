from __future__ import annotations

from enum import StrEnum

from app.core.errors import IllegalStateTransitionError


class Platform(StrEnum):
    FACEBOOK = "facebook"
    INSTAGRAM = "instagram"
    BLUESKY = "bluesky"


class MediaType(StrEnum):
    IMAGE = "image"
    VIDEO = "video"


class AssetStatus(StrEnum):
    INGESTED = "ingested"
    ANALYZING = "analyzing"
    CAPTIONING = "captioning"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    SUBMITTED = "submitted"
    FAILED = "failed"


class CaptionStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"
    SUBMITTED = "submitted"
    FAILED = "failed"


class EventLevel(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


ALLOWED_ASSET_TRANSITIONS: dict[AssetStatus, frozenset[AssetStatus]] = {
    AssetStatus.INGESTED: frozenset(
        {
            AssetStatus.ANALYZING,
            AssetStatus.FAILED,
        }
    ),
    AssetStatus.ANALYZING: frozenset(
        {
            AssetStatus.CAPTIONING,
            AssetStatus.FAILED,
            AssetStatus.INGESTED,  # graceful worker shutdown release
        }
    ),
    AssetStatus.CAPTIONING: frozenset(
        {
            AssetStatus.PENDING_APPROVAL,
            AssetStatus.APPROVED,  # auto_schedule mode
            AssetStatus.SUBMITTED,  # postiz_draft mode direct draft handoff
            AssetStatus.FAILED,
            AssetStatus.INGESTED,  # graceful worker shutdown release if needed
        }
    ),
    AssetStatus.PENDING_APPROVAL: frozenset(
        {
            AssetStatus.APPROVED,
            AssetStatus.REJECTED,
            AssetStatus.CAPTIONING,  # /regenerate
        }
    ),
    AssetStatus.APPROVED: frozenset(
        {
            AssetStatus.SUBMITTED,
            AssetStatus.FAILED,
        }
    ),
    AssetStatus.REJECTED: frozenset(),
    AssetStatus.SUBMITTED: frozenset(
        {
            AssetStatus.FAILED,  # sync job discovers downstream publish failure
        }
    ),
    AssetStatus.FAILED: frozenset(
        {
            AssetStatus.INGESTED,
            AssetStatus.ANALYZING,
            AssetStatus.CAPTIONING,
            AssetStatus.APPROVED,
        }
    ),
}


def can_transition(current: str | AssetStatus, target: str | AssetStatus) -> bool:
    cur = AssetStatus(current)
    tgt = AssetStatus(target)
    return tgt in ALLOWED_ASSET_TRANSITIONS[cur]


def assert_transition(current: str | AssetStatus, target: str | AssetStatus) -> AssetStatus:
    """Validate an asset status transition or raise IllegalStateTransitionError."""
    cur = AssetStatus(current)
    tgt = AssetStatus(target)
    if tgt not in ALLOWED_ASSET_TRANSITIONS[cur]:
        raise IllegalStateTransitionError(current=cur.value, target=tgt.value)
    return tgt
