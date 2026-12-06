from __future__ import annotations

import asyncio
import signal

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import update

import app.core.models_registry  # noqa: F401
from app.approvals.notifier import build_notifier
from app.assets.models import Asset
from app.assets.state import AssetStatus
from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, create_session_maker
from app.core.logging import configure_logging
from app.integrations.drive import GoogleDriveClient
from app.integrations.media import FfmpegFrameExtractor
from app.integrations.postiz import PostizClient
from app.integrations.providers import build_ai_providers
from app.worker.jobs.ingest import run_ingest_cycle
from app.worker.jobs.process import run_process_cycle
from app.worker.jobs.submit import run_submit_cycle
from app.worker.jobs.sync import run_sync_cycle

logger = structlog.get_logger(__name__)


async def release_inflight_assets(database_url: str) -> int:
    """Release claimed analyzing rows back to ingested on graceful shutdown."""
    engine = create_db_engine(database_url)
    session_maker = create_session_maker(engine)
    try:
        async with session_maker() as session:
            result = await session.execute(
                update(Asset)
                .where(Asset.status == AssetStatus.ANALYZING.value)
                .values(status=AssetStatus.INGESTED.value)
            )
            await session.commit()
            return int(result.rowcount or 0)  # type: ignore[attr-defined]
    finally:
        await engine.dispose()


async def run_worker(settings: Settings | None = None) -> None:
    cfg = settings or get_settings()
    configure_logging(cfg.log_level)

    engine = create_db_engine(cfg.database_url)
    session_maker = create_session_maker(engine)
    postiz_client = PostizClient(
        base_url=cfg.postiz_base_url,
        api_key=cfg.postiz_api_key.get_secret_value(),
        create_post_max_per_hour=cfg.postiz_create_post_max_per_hour,
    )
    drive_client = GoogleDriveClient(
        credentials_file=cfg.google_credentials_file,
        max_media_bytes=cfg.max_media_bytes,
    )
    frame_extractor = FfmpegFrameExtractor()
    ai_providers = build_ai_providers(cfg, frame_extractor=frame_extractor)
    notifier = build_notifier(cfg)

    scheduler = AsyncIOScheduler(timezone="UTC")
    # DRIVE_POLL_SECONDS is the ingest-gate tick. Brands with daily_run_time only
    # ingest when local time crosses that window (and once per brand-local day);
    # brands with daily_run_time=None still poll every tick.
    # Set WORKER_INGEST_ENABLED=false for OpenAPI dry-runs so files stay in Inbox
    # until POST /drive/sync-now (force=True) or POST /brands/{id}/run.
    if cfg.worker_ingest_enabled and cfg.drive_enabled:
        scheduler.add_job(
            run_ingest_cycle,
            "interval",
            seconds=cfg.drive_poll_seconds,
            kwargs={"session_maker": session_maker, "drive": drive_client},
            id="ingest",
            max_instances=1,
            coalesce=True,
        )
    else:
        logger.info(
            "worker_ingest_disabled",
            worker_ingest_enabled=cfg.worker_ingest_enabled,
            drive_enabled=cfg.drive_enabled,
        )
    scheduler.add_job(
        run_process_cycle,
        "interval",
        seconds=30,
        kwargs={
            "session_maker": session_maker,
            "drive": drive_client,
            "analyzer": ai_providers.analyzer,
            "caption_writer": ai_providers.caption_writer,
            "postiz": postiz_client,
            "notifier": notifier,
            "settings": cfg,
            "frame_extractor": frame_extractor,
        },
        id="process",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_submit_cycle,
        "interval",
        seconds=30,
        kwargs={
            "session_maker": session_maker,
            "postiz": postiz_client,
        },
        id="submit",
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        run_sync_cycle,
        "interval",
        minutes=15,
        kwargs={
            "session_maker": session_maker,
            "postiz": postiz_client,
        },
        id="sync",
        max_instances=1,
        coalesce=True,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    scheduler.start()
    await logger.ainfo(
        "sidecar_worker_started",
        env=cfg.app_env,
        drive_poll_seconds=cfg.drive_poll_seconds,
    )

    try:
        await stop_event.wait()
    finally:
        scheduler.shutdown(wait=True)
        await ai_providers.aclose()
        await postiz_client.aclose()
        await engine.dispose()
        released = await release_inflight_assets(cfg.database_url)
        await logger.ainfo("sidecar_worker_stopped", released_rows=released)


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
