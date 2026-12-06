from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.brands.models import Brand
from app.core.config import Settings
from app.drive.service import run_drive_publish_now, run_drive_sync_now
from pydantic import SecretStr


def _settings(**overrides: object) -> Settings:
    base = dict(
        app_env="dev",
        log_level="WARNING",
        database_url="postgresql+psycopg://app:pw@localhost:5432/sidecar",
        jwt_secret=SecretStr("drive-test-jwt-secret-key-at-least-32chars"),
        admin_email="admin@example.com",
        admin_password=SecretStr("admin-password-123"),
        gemini_api_key=SecretStr("gemini-key"),
        google_credentials_file="/tmp/google.json",
        drive_enabled=True,
        postiz_enabled=True,
    )
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def _brand(
    *,
    brand_id: uuid.UUID | None = None,
    automation_mode: str = "auto_schedule",
    is_active: bool = True,
) -> Brand:
    return Brand(
        id=brand_id or uuid.uuid4(),
        name="Savanna",
        slug=f"savanna-{uuid.uuid4().hex[:8]}",
        guide={"voice": "warm"},
        drive_inbox_folder_id="inbox",
        drive_processed_folder_id="processed",
        automation_mode=automation_mode,
        timezone="UTC",
        is_active=is_active,
        use_channel_timeslots=True,
    )


@pytest.mark.asyncio
async def test_sync_now_auto_schedule_skips_approve_pending_and_scopes_brand() -> None:
    brand = _brand(automation_mode="auto_schedule")
    session_maker = MagicSessionMaker()
    drive = AsyncMock()
    analyzer = AsyncMock()
    caption_writer = AsyncMock()
    postiz = AsyncMock()
    settings = _settings()

    with (
        patch(
            "app.drive.service._require_active_brand",
            new=AsyncMock(return_value=brand),
        ) as require_brand,
        patch(
            "app.drive.service.run_ingest_cycle",
            new=AsyncMock(return_value=1),
        ) as ingest,
        patch(
            "app.drive.service.run_process_cycle",
            new=AsyncMock(return_value=1),
        ) as process,
        patch(
            "app.drive.service._approve_and_submit_pending",
            new=AsyncMock(return_value=(0, 0, [])),
        ) as approve,
        patch(
            "app.drive.service._recent_asset_summaries",
            new=AsyncMock(return_value=[]),
        ),
    ):
        result = await run_drive_sync_now(
            session_maker,
            brand_id=brand.id,
            drive=drive,
            analyzer=analyzer,
            caption_writer=caption_writer,
            postiz=postiz,
            notifier=None,
            settings=settings,
            max_items=3,
        )

    require_brand.assert_awaited_once_with(session_maker, brand.id)
    ingest.assert_awaited_once()
    assert ingest.await_args.kwargs["brand_id"] == brand.id
    assert ingest.await_args.kwargs["force"] is True
    process.assert_awaited_once()
    assert process.await_args.kwargs["brand_id"] == brand.id
    assert process.await_args.kwargs["defer_publish"] is False
    approve.assert_not_awaited()
    assert result.ingested_count == 1
    assert result.processed_count == 1
    assert result.approved_count == 0
    assert result.submitted_count == 0


@pytest.mark.asyncio
async def test_sync_now_approval_required_leaves_pending_no_auto_approve() -> None:
    brand = _brand(automation_mode="approval_required")
    session_maker = MagicSessionMaker()
    settings = _settings()

    with (
        patch(
            "app.drive.service._require_active_brand",
            new=AsyncMock(return_value=brand),
        ),
        patch(
            "app.drive.service.run_ingest_cycle",
            new=AsyncMock(return_value=1),
        ) as ingest,
        patch(
            "app.drive.service.run_process_cycle",
            new=AsyncMock(return_value=1),
        ) as process,
        patch(
            "app.drive.service._approve_and_submit_pending",
            new=AsyncMock(return_value=(1, 1, [])),
        ) as approve,
        patch(
            "app.drive.service._recent_asset_summaries",
            new=AsyncMock(return_value=[]),
        ),
    ):
        result = await run_drive_sync_now(
            session_maker,
            brand_id=brand.id,
            drive=AsyncMock(),
            analyzer=AsyncMock(),
            caption_writer=AsyncMock(),
            postiz=AsyncMock(),
            notifier=None,
            settings=settings,
            max_items=5,
        )

    assert ingest.await_args.kwargs["brand_id"] == brand.id
    assert process.await_args.kwargs["brand_id"] == brand.id
    assert process.await_args.kwargs["defer_publish"] is True
    approve.assert_not_awaited()
    assert result.approved_count == 0
    assert result.submitted_count == 0


@pytest.mark.asyncio
async def test_publish_now_passes_brand_id() -> None:
    brand = _brand(automation_mode="approval_required")
    settings = _settings()
    with (
        patch(
            "app.drive.service._require_active_brand",
            new=AsyncMock(return_value=brand),
        ),
        patch(
            "app.drive.service._approve_and_submit_pending",
            new=AsyncMock(return_value=(0, 0, [])),
        ) as approve,
        patch(
            "app.drive.service._summaries_for_ids",
            new=AsyncMock(return_value=[]),
        ),
    ):
        await run_drive_publish_now(
            MagicSessionMaker(),
            brand_id=brand.id,
            postiz=AsyncMock(),
            settings=settings,
            max_items=2,
        )
    assert approve.await_args.kwargs["brand_id"] == brand.id
    assert approve.await_args.kwargs.get("scheduled_for") is None
    assert "schedule_in" not in approve.await_args.kwargs


@pytest.mark.asyncio
async def test_approve_and_submit_pending_filters_by_brand_id() -> None:
    from app.drive.service import _approve_and_submit_pending

    brand_id = uuid.uuid4()
    matching = uuid.uuid4()
    execute_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [matching]),
    )

    class _Session:
        async def __aenter__(self) -> _Session:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def execute(self, stmt: object) -> object:
            # Ensure brand filter was applied by checking compiled where clause text
            where = str(stmt)
            assert "brand_id" in where.lower() or "assets.brand_id" in where.lower()
            return execute_result

    session_maker = lambda: _Session()  # noqa: E731

    with (
        patch(
            "app.drive.service.approve_asset",
            new=AsyncMock(),
        ) as approve_asset,
        patch(
            "app.worker.jobs.submit.submit_approved_asset",
            new=AsyncMock(return_value=True),
        ) as submit,
    ):
        approved, submitted, touched = await _approve_and_submit_pending(
            session_maker,  # type: ignore[arg-type]
            postiz=AsyncMock(),
            max_items=5,
            brand_id=brand_id,
        )

    assert approved == 1
    assert submitted == 1
    assert touched == [matching]
    approve_asset.assert_awaited_once()
    submit.assert_awaited_once()


class _DummySession:
    async def __aenter__(self) -> _DummySession:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None


class MagicSessionMaker:
    """Minimal stand-in when recent-summary path opens a session."""

    def __call__(self) -> _DummySession:
        return _DummySession()
