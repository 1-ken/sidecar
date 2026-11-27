from __future__ import annotations

import uuid
from datetime import UTC, datetime

import httpx
import pytest
import respx
from pydantic import ValidationError

from app.assets.state import AssetStatus, assert_transition, can_transition
from app.core.config import Settings
from app.core.errors import AuthenticationError, IllegalStateTransitionError
from app.core.security import (
    constant_time_equals,
    create_access_token,
    create_approval_action_token,
    decode_access_token,
    decode_approval_action_token,
    hash_password,
    verify_password,
)
from app.integrations.postiz import (
    FacebookSettings,
    InstagramSettings,
    PostizAmbiguousTimeoutError,
    PostizAuthError,
    PostizClient,
    PostizMediaRef,
    PostizPermanentError,
    PostizRateLimitError,
)


def test_state_machine_legal_and_illegal_transitions() -> None:
    assert assert_transition(AssetStatus.INGESTED, AssetStatus.ANALYZING) == AssetStatus.ANALYZING
    assert assert_transition("analyzing", "captioning") == AssetStatus.CAPTIONING
    assert assert_transition("captioning", "pending_approval") == AssetStatus.PENDING_APPROVAL
    assert assert_transition("captioning", "submitted") == AssetStatus.SUBMITTED
    assert assert_transition("pending_approval", "approved") == AssetStatus.APPROVED
    assert assert_transition("pending_approval", "rejected") == AssetStatus.REJECTED
    assert assert_transition("approved", "submitted") == AssetStatus.SUBMITTED
    assert assert_transition("failed", "analyzing") == AssetStatus.ANALYZING
    assert can_transition("rejected", "approved") is False

    with pytest.raises(IllegalStateTransitionError):
        assert_transition(AssetStatus.INGESTED, AssetStatus.SUBMITTED)

    with pytest.raises(IllegalStateTransitionError):
        assert_transition(AssetStatus.REJECTED, AssetStatus.APPROVED)


def test_security_passwords_and_tokens() -> None:
    hashed = hash_password("correct-horse-battery")
    assert verify_password("correct-horse-battery", hashed) is True
    assert verify_password("wrong-password", hashed) is False
    assert constant_time_equals("abc", "abc") is True
    assert constant_time_equals("abc", "abd") is False

    secret = "a-very-long-jwt-secret-for-unit-testing-32"
    token = create_access_token(subject="user-123", secret=secret, expires_minutes=15)
    assert decode_access_token(token=token, secret=secret) == "user-123"

    with pytest.raises(AuthenticationError):
        decode_access_token(token=token, secret="wrong-secret-key-0000000000000000")

    asset_id = uuid.uuid4()
    act_token, jti = create_approval_action_token(
        asset_id=asset_id,
        action="approve",
        secret=secret,
        expires_hours=24,
    )
    claims = decode_approval_action_token(token=act_token, secret=secret)
    assert claims.jti == jti
    assert claims.asset_id == asset_id
    assert claims.action == "approve"


def test_settings_fail_fast_on_short_jwt_secret() -> None:
    with pytest.raises(ValidationError):
        Settings(
            database_url="postgresql+psycopg://app:pw@localhost:5432/db",
            jwt_secret="too-short",
            admin_email="a@b.com",
            admin_password="pw",
            anthropic_api_key="sk-ant",
            postiz_api_key="pk",
        )


def test_uvicorn_entrypoint_attr_resolves_to_fastapi_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    from fastapi import FastAPI

    import app.main as main_mod
    from app.core.config import get_settings

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://app:pw@localhost:5432/db")
    monkeypatch.setenv("JWT_SECRET", "a-very-long-jwt-secret-for-unit-testing-32")
    monkeypatch.setenv("ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("ADMIN_PASSWORD", "test-password")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("POSTIZ_API_KEY", "postiz-test")
    get_settings.cache_clear()
    main_mod.__dict__.pop("app", None)
    reloaded = importlib.reload(main_mod)
    assert isinstance(reloaded.app, FastAPI)
    get_settings.cache_clear()


@respx.mock
async def test_postiz_client_headers_error_mapping_and_rate_limit() -> None:
    base = "http://postiz.test/api/public/v1"
    client = PostizClient(base_url=base, api_key="raw-secret-key", create_post_max_per_hour=1)
    try:
        route = respx.get(f"{base}/is-connected").mock(
            return_value=httpx.Response(200, json={"connected": True})
        )
        assert await client.check_connected() is True
        # Spec §7.3: Authorization header must carry raw API key without Bearer prefix
        assert route.calls[0].request.headers["Authorization"] == "raw-secret-key"

        respx.get(f"{base}/integrations").mock(
            return_value=httpx.Response(401, json={"msg": "Invalid API key"})
        )
        with pytest.raises(PostizAuthError):
            await client.list_integrations()

        respx.delete(f"{base}/posts/bad").mock(
            return_value=httpx.Response(400, json={"msg": "Bad request"})
        )
        with pytest.raises(PostizPermanentError):
            await client.delete_post("bad")

        # Create-post rate limit: 1 allowed per hour -> second call throttled locally
        respx.post(f"{base}/posts").mock(
            return_value=httpx.Response(
                200,
                json=[{"postId": "post-1", "integration": "int-fb"}],
            )
        )
        post_id = await client.create_single_platform_post(
            post_type="draft",
            target_date=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
            integration_id="int-fb",
            content="Jambo Kenya #BrandName",
            media=[PostizMediaRef(id="m1", path="/uploads/a.jpg")],
            settings=FacebookSettings(),
        )
        assert post_id == "post-1"

        with pytest.raises(PostizRateLimitError) as exc_info:
            await client.create_single_platform_post(
                post_type="draft",
                target_date=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
                integration_id="int-ig",
                content="Jambo IG #BrandName",
                media=[PostizMediaRef(id="m1", path="/uploads/a.jpg")],
                settings=InstagramSettings(post_type="post"),
            )
        assert exc_info.value.source == "local_bucket"
    finally:
        await client.aclose()


@respx.mock
async def test_postiz_ambiguous_timeout_deduplicates_via_get_posts() -> None:
    base = "http://postiz.test/api/public/v1"
    client = PostizClient(base_url=base, api_key="raw-secret-key", create_post_max_per_hour=10)
    target_dt = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    try:
        post_route = respx.post(f"{base}/posts").mock(
            side_effect=httpx.ReadTimeout("timed out waiting for Postiz")
        )
        respx.get(f"{base}/posts").mock(
            return_value=httpx.Response(
                200,
                json={
                    "posts": [
                        {
                            "id": "already-created-post-99",
                            "content": "Caption text #Brand",
                            "publishDate": "2026-12-01T12:00:00.000Z",
                            "state": "QUEUE",
                            "integration": {"id": "int-ig", "providerIdentifier": "instagram"},
                        }
                    ]
                },
            )
        )
        adopted_id = await client.create_single_platform_post(
            post_type="schedule",
            target_date=target_dt,
            integration_id="int-ig",
            content="Caption text #Brand",
            media=[PostizMediaRef(id="m1", path="/uploads/pic.jpg")],
            settings=InstagramSettings(post_type="post"),
        )
        assert adopted_id == "already-created-post-99"
        # POST /posts was called only ONCE because GET /posts found the post!
        assert post_route.call_count == 1
    finally:
        await client.aclose()


@respx.mock
async def test_postiz_ambiguous_timeout_raises_when_missing_after_retries() -> None:
    base = "http://postiz.test/api/public/v1"
    client = PostizClient(base_url=base, api_key="raw-secret-key", create_post_max_per_hour=10)
    try:
        respx.post(f"{base}/posts").mock(side_effect=httpx.ReadTimeout("timed out"))
        respx.get(f"{base}/posts").mock(return_value=httpx.Response(200, json={"posts": []}))
        with pytest.raises(PostizAmbiguousTimeoutError):
            await client.create_single_platform_post(
                post_type="schedule",
                target_date=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
                integration_id="int-fb",
                content="Never landed",
                media=[],
                settings=FacebookSettings(),
                max_attempts=1,
            )
    finally:
        await client.aclose()
