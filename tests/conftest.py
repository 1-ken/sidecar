from __future__ import annotations

import os
from collections.abc import AsyncIterator

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import app.core.models_registry  # noqa: F401
from app.auth.service import ensure_admin_user
from app.core.config import Settings, get_settings
from app.core.db import Base, create_db_engine, create_session_maker
from app.integrations.postiz import PostizClient
from app.main import create_app

POSTIZ_TEST_BASE_URL = "http://postiz.test/api/public/v1"
TEST_ADMIN_EMAIL = "admin@example.com"
TEST_ADMIN_PASSWORD = "test-admin-password-123"
TEST_JWT_SECRET = "unit-and-integration-test-jwt-secret-key-32chars"
TEST_POSTIZ_API_KEY = "raw-postiz-api-key-test"


def build_test_settings(database_url: str | None = None) -> Settings:
    db_url = database_url or os.environ.get(
        "TEST_DATABASE_URL",
        "sqlite+aiosqlite:///:memory:",
    )
    return Settings(
        app_env="test",
        log_level="WARNING",
        api_prefix="/api/v1",
        cors_origins="http://localhost:3001",
        app_base_url="http://sidecar.test",
        database_url=db_url,
        jwt_secret=SecretStr(TEST_JWT_SECRET),
        access_token_minutes=60,
        approval_link_hours=72,
        admin_email=TEST_ADMIN_EMAIL,
        admin_password=SecretStr(TEST_ADMIN_PASSWORD),
        analyzer_provider="gemini",
        caption_provider="gemini",
        gemini_api_key=SecretStr("gemini-test-key"),
        gemini_model="gemini-2.5-flash",
        anthropic_api_key=SecretStr("sk-ant-test-key"),
        claude_model="claude-sonnet-5-5",
        google_credentials_file="/tmp/fake-google.json",
        drive_poll_seconds=60,
        postiz_base_url=POSTIZ_TEST_BASE_URL,
        postiz_ui_url="http://localhost:4007",
        postiz_api_key=SecretStr(TEST_POSTIZ_API_KEY),
        postiz_create_post_max_per_hour=30,
        approval_mode="postiz_draft",
        notify_channel="email",
        smtp_host="",
        notify_email_to="approver@example.com",
    )


@pytest.fixture
def test_settings() -> Settings:
    db_url = os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql+psycopg://app:changeme@localhost:5433/sidecar_test",
    )
    return build_test_settings(db_url)


@pytest.fixture
async def db_engine(test_settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_db_engine(test_settings.database_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # Clean tables before test for deterministic isolation
    async with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            await conn.execute(table.delete())

    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    maker: async_sessionmaker[AsyncSession] = create_session_maker(db_engine)
    async with maker() as session:
        yield session


@pytest.fixture
async def api_client(
    test_settings: Settings,
    db_engine: AsyncEngine,
) -> AsyncIterator[httpx.AsyncClient]:
    postiz = PostizClient(
        base_url=POSTIZ_TEST_BASE_URL,
        api_key=TEST_POSTIZ_API_KEY,
        create_post_max_per_hour=30,
    )
    fastapi_app = create_app(test_settings, postiz_client=postiz)
    fastapi_app.dependency_overrides[get_settings] = lambda: test_settings

    async with fastapi_app.router.lifespan_context(fastapi_app):
        # Ensure test admin exists in clean DB
        maker = create_session_maker(db_engine)
        async with maker() as session:
            await ensure_admin_user(
                session,
                email=TEST_ADMIN_EMAIL,
                plain_password=TEST_ADMIN_PASSWORD,
            )

        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            yield client

    await postiz.aclose()


@pytest.fixture
async def auth_headers(api_client: httpx.AsyncClient) -> dict[str, str]:
    resp = await api_client.post(
        "/api/v1/auth/login",
        json={"email": TEST_ADMIN_EMAIL, "password": TEST_ADMIN_PASSWORD},
    )
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}
