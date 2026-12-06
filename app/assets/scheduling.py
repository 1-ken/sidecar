"""Hybrid schedule-time resolution for auto_schedule and human-approve paths."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog

from app.assets.intent import AssetIntent
from app.brands.models import Brand, BrandChannel
from app.integrations.postiz import PostizClient, PostizError

logger = structlog.get_logger(__name__)

DEFAULT_POST_HOUR = 9
FIND_SLOT_EPSILON = timedelta(minutes=2)


def resolve_target_post_datetime(intent: AssetIntent) -> datetime:
    """Resolve target UTC timestamp for Postiz CreatePostDto.date (always required)."""
    now_utc = datetime.now(UTC)
    if intent.target_date:
        try:
            parsed_day = date.fromisoformat(intent.target_date)
            candidate = datetime.combine(parsed_day, time(hour=9, minute=0), tzinfo=UTC)
            if candidate > now_utc:
                return candidate
        except ValueError:
            pass
    return (now_utc + timedelta(hours=1)).replace(second=0, microsecond=0)


@dataclass(frozen=True, slots=True)
class ScheduleResolution:
    chosen: datetime
    source: str
    suggested: datetime | None = None
    find_slot: datetime | None = None


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _brand_zone(brand: Brand) -> ZoneInfo:
    try:
        return ZoneInfo(brand.timezone or "UTC")
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def parse_suggested_post_time(raw: str | None) -> datetime | None:
    """Parse AI suggested_post_time ISO string into aware UTC datetime."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        normalized = cleaned.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return _ensure_utc(parsed)


def intent_target_datetime(intent: AssetIntent, *, brand: Brand) -> datetime | None:
    """Build a future UTC datetime from filename intent target_date in brand TZ."""
    if not intent.target_date:
        return None
    try:
        parsed_day = date.fromisoformat(intent.target_date)
    except ValueError:
        return None
    zone = _brand_zone(brand)
    candidate_local = datetime.combine(
        parsed_day,
        time(hour=DEFAULT_POST_HOUR, minute=0),
        tzinfo=zone,
    )
    candidate = candidate_local.astimezone(UTC)
    if candidate > datetime.now(UTC):
        return candidate
    return None


def pick_primary_channel(channels: list[BrandChannel]) -> BrandChannel | None:
    """Prefer active Facebook, else first active channel."""
    active = [ch for ch in channels if ch.is_active]
    if not active:
        return None
    for ch in active:
        if ch.platform == "facebook":
            return ch
    return active[0]


def reconcile_suggested_with_slot(
    *,
    suggested: datetime | None,
    find_slot: datetime | None,
    now_utc: datetime | None = None,
) -> tuple[datetime | None, str]:
    """
    Prefer the later of suggested and find_slot so we never land in a busy slot.
    If find_slot is in the past/near-now, caller may still bump later.
    """
    now = now_utc or datetime.now(UTC)
    sug = _ensure_utc(suggested) if suggested is not None else None
    slot = _ensure_utc(find_slot) if find_slot is not None else None

    if sug is not None and sug <= now:
        sug = None
    if slot is not None and slot <= now:
        # Keep past/near slots as a signal to use type=now downstream; treat as now+1m
        slot = now + timedelta(minutes=1)

    if sug is not None and slot is not None:
        if slot > sug + FIND_SLOT_EPSILON:
            return slot, "find_slot_after_suggestion"
        return sug, "ai_suggestion_reconciled"
    if sug is not None:
        return sug, "ai_suggestion"
    if slot is not None:
        return slot, "find_slot"
    return None, "none"


async def resolve_schedule_datetime(
    *,
    brand: Brand,
    intent: AssetIntent,
    suggested_post_time: str | None = None,
    postiz: PostizClient | None = None,
    channels: list[BrandChannel] | None = None,
) -> ScheduleResolution:
    """
    Resolve a single UTC publish datetime for Postiz create-post.

    When brand.use_channel_timeslots is True, Postiz find-slot (channel time table)
    is authoritative. Otherwise:

    Priority:
    1. Filename intent target_date (future)
    2. AI suggested_post_time reconciled with Postiz find-slot
    3. find-slot alone
    4. resolve_target_post_datetime fallback (now+1h)
    """
    now_utc = datetime.now(UTC)
    intent_dt = intent_target_datetime(intent, brand=brand)
    suggested = parse_suggested_post_time(suggested_post_time)
    raw_use_slots = getattr(brand, "use_channel_timeslots", True)
    use_slots = True if raw_use_slots is None else bool(raw_use_slots)

    find_slot_dt: datetime | None = None
    primary = pick_primary_channel(channels or list(brand.channels))
    if postiz is not None and primary is not None:
        try:
            # Best-effort: load configured slots for observability / future local pick.
            try:
                slots = await postiz.get_integration_timeslots(
                    primary.postiz_integration_id
                )
                await logger.ainfo(
                    "postiz_channel_timeslots",
                    brand_id=str(brand.id),
                    integration_id=primary.postiz_integration_id,
                    slot_count=len(slots),
                    slots=[s.time for s in slots],
                )
            except PostizError as slot_exc:
                await logger.awarning(
                    "postiz_channel_timeslots_failed",
                    brand_id=str(brand.id),
                    integration_id=primary.postiz_integration_id,
                    error=str(slot_exc),
                )

            find_slot_dt = await postiz.find_slot(primary.postiz_integration_id)
            await logger.ainfo(
                "postiz_find_slot",
                brand_id=str(brand.id),
                integration_id=primary.postiz_integration_id,
                find_slot=find_slot_dt.isoformat(),
            )
        except PostizError as exc:
            await logger.awarning(
                "postiz_find_slot_failed",
                brand_id=str(brand.id),
                integration_id=primary.postiz_integration_id,
                error=str(exc),
            )

    if use_slots and find_slot_dt is not None:
        chosen = _ensure_utc(find_slot_dt)
        if chosen <= now_utc:
            chosen = now_utc + timedelta(minutes=1)
        source = "channel_timeslot"
        if intent_dt is not None:
            source = "channel_timeslot_with_filename_intent"
        return ScheduleResolution(
            chosen=chosen,
            source=source,
            suggested=suggested or intent_dt,
            find_slot=find_slot_dt,
        )

    if use_slots and find_slot_dt is None:
        await logger.awarning(
            "channel_timeslot_unavailable_falling_back",
            brand_id=str(brand.id),
        )

    if intent_dt is not None:
        chosen, source = reconcile_suggested_with_slot(
            suggested=intent_dt,
            find_slot=find_slot_dt,
            now_utc=now_utc,
        )
        # Intent is authoritative when present; still push later if find-slot is busier
        if chosen is None:
            chosen = intent_dt
            source = "filename_intent"
        elif source.startswith("find_slot"):
            source = "filename_intent_reconciled_find_slot"
        else:
            source = "filename_intent"
        return ScheduleResolution(
            chosen=_ensure_utc(chosen),
            source=source,
            suggested=suggested or intent_dt,
            find_slot=find_slot_dt,
        )

    chosen, source = reconcile_suggested_with_slot(
        suggested=suggested,
        find_slot=find_slot_dt,
        now_utc=now_utc,
    )
    if chosen is not None:
        return ScheduleResolution(
            chosen=_ensure_utc(chosen),
            source=source,
            suggested=suggested,
            find_slot=find_slot_dt,
        )

    fallback = resolve_target_post_datetime(intent)
    return ScheduleResolution(
        chosen=_ensure_utc(fallback),
        source="fallback_now_plus_one_hour",
        suggested=suggested,
        find_slot=find_slot_dt,
    )
