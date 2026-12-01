from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import APIRouter, FastAPI, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import text

from app.approvals.notifier import Notifier, build_notifier
from app.approvals.router import approvals_router
from app.assets.router import assets_router, events_router, ingest_router
from app.auth.router import router as auth_router
from app.auth.service import LoginRateLimiter, ensure_admin_user
from app.brands.router import router as brands_router
from app.core import models_registry as _models_registry  # noqa: F401 - register ORM models
from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, create_session_maker
from app.core.deps import DBSession, PostizClientDep
from app.core.errors import UpstreamUnavailableError, register_exception_handlers
from app.core.logging import RequestIdMiddleware, configure_logging
from app.drive.router import router as drive_router
from app.integrations.ai import CaptionWriter, MediaAnalyzer
from app.integrations.claude import ClaudeClient, ClaudeGateway
from app.integrations.drive import DriveGateway, GoogleDriveClient
from app.integrations.postiz import PostizClient, PostizError
from app.integrations.providers import build_ai_providers
from app.playground.router import router as playground_router

logger = structlog.get_logger(__name__)


class HealthResponse(BaseModel):
    status: str


class ReadyResponse(BaseModel):
    status: str
    database: str
    postiz: str


def _build_system_router() -> APIRouter:
    router = APIRouter(tags=["system"])

    @router.get(
        "/health",
        response_model=HealthResponse,
        status_code=status.HTTP_200_OK,
    )
    async def health() -> HealthResponse:
        return HealthResponse(status="ok")

    @router.get(
        "/ready",
        response_model=ReadyResponse,
        status_code=status.HTTP_200_OK,
    )
    async def ready(
        session: DBSession,
        postiz: PostizClientDep,
    ) -> ReadyResponse:
        try:
            await session.execute(text("SELECT 1"))
        except Exception as exc:
            raise UpstreamUnavailableError(
                "Database readiness check failed",
                details={"component": "database"},
            ) from exc

        try:
            connected = await postiz.check_connected()
        except PostizError as exc:
            raise UpstreamUnavailableError(
                f"Postiz readiness check failed: {exc}",
                details={"component": "postiz"},
            ) from exc

        if not connected:
            raise UpstreamUnavailableError(
                "Postiz reported not connected",
                details={"component": "postiz"},
            )

        return ReadyResponse(status="ready", database="ok", postiz="ok")

    return router


def create_app(
    settings: Settings | None = None,
    *,
    postiz_client: PostizClient | None = None,
    drive_client: DriveGateway | None = None,
    claude_client: ClaudeGateway | None = None,
    media_analyzer: MediaAnalyzer | None = None,
    caption_writer: CaptionWriter | None = None,
    notifier: Notifier | None = None,
) -> FastAPI:
    """FastAPI application factory with lifespan-managed resources."""
    cfg = settings or get_settings()
    configure_logging(cfg.log_level)

    is_prod = cfg.app_env == "prod"

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_db_engine(cfg.database_url)
        session_maker = create_session_maker(engine)
        owned_postiz = postiz_client is None
        owned_claude = claude_client is None and cfg.anthropic_api_key is not None

        active_postiz = postiz_client or PostizClient(
            base_url=cfg.postiz_base_url,
            api_key=cfg.postiz_api_key.get_secret_value(),
            create_post_max_per_hour=cfg.postiz_create_post_max_per_hour,
        )
        active_drive: DriveGateway = drive_client or GoogleDriveClient(
            credentials_file=cfg.google_credentials_file,
            max_media_bytes=cfg.max_media_bytes,
        )
        active_claude: ClaudeGateway | None = claude_client or (
            ClaudeClient(
                api_key=cfg.anthropic_api_key.get_secret_value(),
                model=cfg.claude_model,
            )
            if cfg.anthropic_api_key is not None
            else None
        )
        active_notifier: Notifier = notifier or build_notifier(cfg)

        app.state.settings = cfg
        app.state.engine = engine
        app.state.session_maker = session_maker
        ai_bundle = (
            build_ai_providers(cfg)
            if media_analyzer is None or caption_writer is None
            else None
        )
        app.state.postiz_client = active_postiz
        app.state.drive_client = active_drive
        app.state.claude_client = active_claude
        app.state.media_analyzer = media_analyzer or (
            ai_bundle.analyzer if ai_bundle is not None else active_claude
        )
        app.state.caption_writer = caption_writer or (
            ai_bundle.caption_writer if ai_bundle is not None else active_claude
        )
        app.state.notifier = active_notifier
        app.state.login_rate_limiter = LoginRateLimiter(
            max_attempts=cfg.login_rate_limit_per_minute,
            window_seconds=60.0,
        )

        try:
            async with session_maker() as session:
                await ensure_admin_user(
                    session,
                    email=str(cfg.admin_email),
                    plain_password=cfg.admin_password.get_secret_value(),
                )
        except Exception as exc:
            await logger.awarning(
                "admin_bootstrap_skipped",
                reason=str(exc),
            )

        await logger.ainfo("sidecar_api_started", env=cfg.app_env)
        try:
            yield
        finally:
            if owned_claude and isinstance(active_claude, ClaudeClient):
                await active_claude.aclose()
            if owned_postiz:
                await active_postiz.aclose()
            await engine.dispose()
            await logger.ainfo("sidecar_api_stopped")

    fastapi_app = FastAPI(
        title="Postiz Sidecar API",
        version="0.1.0",
        docs_url=None if is_prod else "/docs",
        redoc_url=None if is_prod else "/redoc",
        openapi_url=None if is_prod else "/openapi.json",
        lifespan=lifespan,
    )

    fastapi_app.add_middleware(RequestIdMiddleware)
    fastapi_app.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
    )

    register_exception_handlers(fastapi_app)

    api_router = APIRouter(prefix=cfg.api_prefix)
    api_router.include_router(playground_router)
    api_router.include_router(drive_router)
    api_router.include_router(_build_system_router())
    api_router.include_router(auth_router)
    api_router.include_router(brands_router)
    api_router.include_router(assets_router)
    api_router.include_router(approvals_router)
    api_router.include_router(ingest_router)
    api_router.include_router(events_router)
    fastapi_app.include_router(api_router)

    return fastapi_app


def __getattr__(name: str) -> Any:
    if name == "app":
        instance = create_app()
        globals()["app"] = instance
        return instance
    msg = f"module '{__name__}' has no attribute '{name}'"
    raise AttributeError(msg)
