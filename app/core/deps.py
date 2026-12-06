from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.approvals.notifier import Notifier
from app.auth.models import User
from app.auth.service import LoginRateLimiter, get_user_by_id
from app.core.config import Settings, get_settings
from app.core.errors import AuthenticationError
from app.core.pagination import PageParams, get_page_params
from app.core.security import constant_time_equals, decode_access_token
from app.integrations.ai import CaptionWriter, MediaAnalyzer
from app.integrations.claude import ClaudeGateway
from app.integrations.drive import DriveGateway
from app.integrations.postiz import PostizClient

_bearer_scheme = HTTPBearer(auto_error=False)


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    session_maker: async_sessionmaker[AsyncSession] = request.app.state.session_maker
    async with session_maker() as session:
        yield session


def get_postiz_client(request: Request) -> PostizClient:
    client: PostizClient = request.app.state.postiz_client
    return client


def get_drive_client(request: Request) -> DriveGateway:
    client: DriveGateway = request.app.state.drive_client
    return client


def get_claude_client(request: Request) -> ClaudeGateway:
    client: ClaudeGateway = request.app.state.claude_client
    return client


def get_media_analyzer(request: Request) -> MediaAnalyzer:
    analyzer: MediaAnalyzer = request.app.state.media_analyzer
    return analyzer


def get_caption_writer(request: Request) -> CaptionWriter:
    writer: CaptionWriter = request.app.state.caption_writer
    return writer


def get_notifier(request: Request) -> Notifier:
    notifier: Notifier = request.app.state.notifier
    return notifier


def get_login_rate_limiter(request: Request) -> LoginRateLimiter:
    limiter: LoginRateLimiter = request.app.state.login_rate_limiter
    return limiter


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> User:
    if credentials is None or not credentials.credentials:
        raise AuthenticationError("Missing bearer authorization credentials")

    raw_token = credentials.credentials.strip()

    # Machine / Nest proxy auth: SIDECAR_SERVICE_TOKEN or legacy STATIC_API_KEY
    for secret in (settings.sidecar_service_token, settings.static_api_key):
        if secret is None:
            continue
        configured_key = secret.get_secret_value()
        if configured_key and constant_time_equals(raw_token, configured_key):
            return User(
                id=uuid.UUID(int=0),
                email=str(settings.admin_email),
                password_hash="service-token",  # noqa: S106
                is_active=True,
            )

    subject = decode_access_token(
        token=raw_token,
        secret=settings.jwt_secret.get_secret_value(),
    )
    try:
        user_id = uuid.UUID(subject)
    except ValueError as exc:
        raise AuthenticationError("Malformed user subject in token") from exc

    user = await get_user_by_id(session, user_id)
    if user is None or not user.is_active:
        raise AuthenticationError("Authenticated user no longer active")
    return user


async def get_playground_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> User | None:
    """Require auth in prod; allow unauthenticated interactive /docs usage in dev/test."""
    if settings.app_env != "prod":
        return None
    return await get_current_user(credentials=credentials, session=session, settings=settings)


DBSession = Annotated[AsyncSession, Depends(get_db_session)]
CurrentSettings = Annotated[Settings, Depends(get_settings)]
CurrentUser = Annotated[User, Depends(get_current_user)]
PlaygroundUser = Annotated[User | None, Depends(get_playground_user)]
PostizClientDep = Annotated[PostizClient, Depends(get_postiz_client)]
DriveClientDep = Annotated[DriveGateway, Depends(get_drive_client)]
ClaudeClientDep = Annotated[ClaudeGateway, Depends(get_claude_client)]
MediaAnalyzerDep = Annotated[MediaAnalyzer, Depends(get_media_analyzer)]
CaptionWriterDep = Annotated[CaptionWriter, Depends(get_caption_writer)]
NotifierDep = Annotated[Notifier, Depends(get_notifier)]
LoginLimiterDep = Annotated[LoginRateLimiter, Depends(get_login_rate_limiter)]
PageParamsDep = Annotated[PageParams, Depends(get_page_params)]
