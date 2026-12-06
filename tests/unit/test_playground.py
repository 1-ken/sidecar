from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock

import httpx
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.assets.intent import AssetIntent
from app.brands.schemas import BrandGuide
from app.core.config import Settings, get_settings
from app.core.deps import get_db_session
from app.integrations.ai import (
    CaptionGenerationResult,
    GeneratedCaptionsPayload,
    MediaAnalysisResult,
    TokenUsage,
)
from app.main import create_app


class _StubMediaAnalyzer:
    provider_name: str = "gemini"

    def __init__(self) -> None:
        self.calls: list[tuple[str, Literal["image", "video"]]] = []

    async def analyze(
        self,
        media_path: Path,
        *,
        mime_type: str,
        media_type: Literal["image", "video"],
    ) -> MediaAnalysisResult:
        assert await asyncio.to_thread(media_path.exists)
        self.calls.append((mime_type, media_type))
        return MediaAnalysisResult(
            summary="1. Content: Handcrafted leather bag on a wooden table.",
            usage=TokenUsage(input_tokens=150, output_tokens=40),
        )


class _StubCaptionWriter:
    provider_name: str = "gemini"

    def __init__(self, responses: list[GeneratedCaptionsPayload]) -> None:
        self._responses = list(responses)
        self.feedbacks: list[list[str] | None] = []

    async def generate_captions(
        self,
        *,
        analysis: str,
        guide: BrandGuide,
        intent: AssetIntent,
        violation_feedback: list[str] | None = None,
    ) -> CaptionGenerationResult:
        assert analysis
        assert guide.voice
        _ = intent
        self.feedbacks.append(violation_feedback)
        payload = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        return CaptionGenerationResult(
            captions=payload,
            usage=TokenUsage(input_tokens=200, output_tokens=55),
        )


def _standalone_settings() -> Settings:
    return Settings(
        app_env="dev",
        log_level="WARNING",
        database_url="postgresql+psycopg://app:pw@localhost:5432/sidecar",
        jwt_secret=SecretStr("standalone-test-jwt-secret-key-32chars"),
        admin_email="admin@example.com",
        admin_password=SecretStr("admin-password-123"),
        analyzer_provider="gemini",
        caption_provider="gemini",
        gemini_api_key=SecretStr("gemini-test-key"),
        gemini_model="gemini-3.5-flash-lite",
        drive_enabled=False,
        postiz_enabled=False,
        postiz_api_key="test-postiz-key",
    )


async def _override_fake_db() -> AsyncIterator[AsyncSession]:
    session = AsyncMock(spec=AsyncSession)
    session.execute = AsyncMock()
    yield session


async def test_playground_generate_minimal_image_upload_no_auth_required() -> None:
    cfg = _standalone_settings()
    analyzer = _StubMediaAnalyzer()
    writer = _StubCaptionWriter(
        [
            GeneratedCaptionsPayload(
                caption_facebook="Built for everyday adventures in Nairobi.",
                caption_instagram="Built for everyday adventures in Nairobi ✨",
                caption_bluesky="Handcrafted for Nairobi #SavannaCraft",
            )
        ]
    )
    app = create_app(cfg, media_analyzer=analyzer, caption_writer=writer)
    app.dependency_overrides[get_settings] = lambda: cfg
    app.dependency_overrides[get_db_session] = _override_fake_db

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Store state directly since lifespan isn't needed with overridden DB
        app.state.media_analyzer = analyzer
        app.state.caption_writer = writer

        resp = await client.post(
            "/api/v1/playground/generate",
            files={"file": ("bag.jpg", b"\xff\xd8\xff\xe0fake-jpeg-bytes", "image/jpeg")},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["filename"] == "bag.jpg"
    assert data["media_type"] == "image"
    assert data["analyzer_provider"] == "gemini"
    assert data["caption_provider"] == "gemini"
    assert data["attempts"] == 1
    assert "Handcrafted leather bag" in data["analysis"]
    assert "Nairobi" in data["caption_instagram"]


async def test_playground_generate_applies_optional_overrides_and_retries_violations() -> None:
    cfg = _standalone_settings()
    analyzer = _StubMediaAnalyzer()
    writer = _StubCaptionWriter(
        [
            # Attempt 1 violates banned_words ('cheap') and misses #MyShop
            GeneratedCaptionsPayload(
                caption_facebook="Super cheap leather bags!",
                caption_instagram="Super cheap leather bags!",
                caption_bluesky="cheap bags",
            ),
            # Attempt 2 fixes both
            GeneratedCaptionsPayload(
                caption_facebook="Timeless handcrafted leather bags. DM us #MyShop",
                caption_instagram="Timeless handcrafted leather bags. DM us #MyShop #Kenya",
                caption_bluesky="Timeless leather #MyShop",
            ),
        ]
    )
    app = create_app(cfg, media_analyzer=analyzer, caption_writer=writer)
    app.dependency_overrides[get_settings] = lambda: cfg
    app.dependency_overrides[get_db_session] = _override_fake_db
    app.state.media_analyzer = analyzer
    app.state.caption_writer = writer

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/playground/generate",
            files={"file": ("bag.png", b"\x89PNG\r\n\x1a\nfake-png", "image/png")},
            data={
                "brand_id": "",  # Swagger UI often sends empty string for blank optional fields
                "hashtags_always": "#MyShop",
                "hashtags_pool": "#Kenya",
                "banned_words": "cheap",
                "cta": "DM us",
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["attempts"] == 2
    assert "#MyShop" in data["caption_facebook"]
    assert writer.feedbacks[0] is None
    assert writer.feedbacks[1] is not None


async def test_playground_rejects_unsupported_file_type() -> None:
    cfg = _standalone_settings()
    analyzer = _StubMediaAnalyzer()
    writer = _StubCaptionWriter(
        [GeneratedCaptionsPayload(caption_facebook="ok", caption_instagram="ok", caption_bluesky="ok #SavannaCraft")]
    )
    app = create_app(cfg, media_analyzer=analyzer, caption_writer=writer)
    app.dependency_overrides[get_settings] = lambda: cfg
    app.dependency_overrides[get_db_session] = _override_fake_db
    app.state.media_analyzer = analyzer
    app.state.caption_writer = writer

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/playground/generate",
            files={"file": ("notes.txt", b"hello world", "text/plain")},
        )

    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_ready_reports_postiz_disabled_in_standalone_mode() -> None:
    cfg = _standalone_settings()
    analyzer = _StubMediaAnalyzer()
    writer = _StubCaptionWriter(
        [GeneratedCaptionsPayload(caption_facebook="ok", caption_instagram="ok", caption_bluesky="ok #SavannaCraft")]
    )
    app = create_app(cfg, media_analyzer=analyzer, caption_writer=writer)
    app.dependency_overrides[get_settings] = lambda: cfg
    app.dependency_overrides[get_db_session] = _override_fake_db
    app.state.postiz_client = AsyncMock()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v1/ready")

    assert resp.status_code == 200
    assert resp.json() == {"status": "ready", "database": "ok", "postiz": "disabled"}
