from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from app.assets.intent import AssetIntent
from app.brands.schemas import BrandGuide
from app.core.config import Settings
from app.integrations.ai import AIPermanentError, GeneratedCaptionsPayload
from app.integrations.claude import ClaudeMediaAnalyzer
from app.integrations.gemini import GeminiClient
from app.integrations.providers import build_ai_providers


class _FakeGeminiFiles:
    def __init__(self, states: list[str]) -> None:
        self._states = list(states)
        self.uploaded: list[dict[str, Any]] = []
        self.deleted: list[str] = []

    async def upload(self, *, file: str, config: dict[str, Any]) -> Any:
        self.uploaded.append({"file": file, "config": config})
        return SimpleNamespace(name="files/test-video-123")

    async def get(self, *, name: str) -> Any:
        state_str = self._states.pop(0) if len(self._states) > 1 else self._states[0]
        return SimpleNamespace(name=name, state=SimpleNamespace(name=state_str))

    async def delete(self, *, name: str) -> None:
        self.deleted.append(name)


class _FakeGeminiModels:
    def __init__(self, response: Any) -> None:
        self._response = response
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self._response


def _make_fake_gemini_client(
    *,
    response: Any,
    file_states: list[str] | None = None,
) -> tuple[Any, _FakeGeminiFiles, _FakeGeminiModels]:
    files = _FakeGeminiFiles(file_states or ["ACTIVE"])
    models = _FakeGeminiModels(response)
    aio = SimpleNamespace(files=files, models=models)
    return SimpleNamespace(aio=aio), files, models


def _sample_guide() -> BrandGuide:
    return BrandGuide.model_validate(
        {
            "voice": "Friendly Kenyan English",
            "banned_words": ["cheap"],
            "hashtags": {"always": ["#Brand"], "pool": ["#Nairobi"]},
            "emoji_rules": "max 2",
            "cta_patterns": ["DM us"],
        }
    )


async def test_gemini_analyze_small_image_uses_inline_bytes(tmp_path: Path) -> None:
    img = tmp_path / "photo.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0test-jpeg")

    fake_resp = SimpleNamespace(
        text="Content: Iced coffee on a wooden table. Language: English.",
        usage_metadata=SimpleNamespace(
            prompt_token_count=120,
            candidates_token_count=45,
            cached_content_token_count=0,
        ),
    )
    fake_sdk, files, models = _make_fake_gemini_client(response=fake_resp)
    client = GeminiClient(api_key="test-key", model="gemini-2.5-flash", client=fake_sdk)

    result = await client.analyze(img, mime_type="image/jpeg", media_type="image")

    assert "Iced coffee" in result.summary
    assert result.usage.input_tokens == 120
    assert result.usage.output_tokens == 45
    assert files.uploaded == []
    assert len(models.calls) == 1


async def test_gemini_analyze_video_uses_file_api_polls_and_cleans_up(tmp_path: Path) -> None:
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"fake-mp4-data")

    fake_resp = SimpleNamespace(
        text="Content: Barista pouring latte art. Spoken words: Karibu sana! Language: Swahili.",
        usage_metadata=SimpleNamespace(
            prompt_token_count=500,
            candidates_token_count=80,
            cached_content_token_count=0,
        ),
    )
    fake_sdk, files, models = _make_fake_gemini_client(
        response=fake_resp,
        file_states=["PROCESSING", "ACTIVE"],
    )
    client = GeminiClient(
        api_key="test-key",
        model="gemini-2.5-flash",
        client=fake_sdk,
        poll_interval_seconds=0.001,
    )

    result = await client.analyze(video, mime_type="video/mp4", media_type="video")

    assert "Karibu sana" in result.summary
    assert len(files.uploaded) == 1
    assert files.deleted == ["files/test-video-123"]
    assert len(models.calls) == 1


async def test_gemini_analyze_video_raises_on_failed_file_state(tmp_path: Path) -> None:
    video = tmp_path / "bad.mp4"
    video.write_bytes(b"corrupt")

    fake_sdk, files, _ = _make_fake_gemini_client(
        response=SimpleNamespace(text=""),
        file_states=["FAILED"],
    )
    client = GeminiClient(
        api_key="test-key",
        model="gemini-2.5-flash",
        client=fake_sdk,
        poll_interval_seconds=0.001,
    )

    with pytest.raises(AIPermanentError, match="processing failed"):
        await client.analyze(video, mime_type="video/mp4", media_type="video")

    assert files.deleted == ["files/test-video-123"]


async def test_gemini_generate_captions_returns_structured_payload() -> None:
    payload = GeneratedCaptionsPayload(
        caption_facebook="Fresh coffee in Nairobi #Brand",
        caption_instagram="Fresh coffee in Nairobi #Brand #Nairobi",
        caption_bluesky="Handcrafted for Nairobi #SavannaCraft",
    )
    fake_resp = SimpleNamespace(
        parsed=payload,
        text=payload.model_dump_json(),
        usage_metadata=SimpleNamespace(
            prompt_token_count=300,
            candidates_token_count=60,
            cached_content_token_count=0,
        ),
    )
    fake_sdk, _, models = _make_fake_gemini_client(response=fake_resp)
    client = GeminiClient(api_key="test-key", model="gemini-2.5-flash", client=fake_sdk)

    result = await client.generate_captions(
        analysis="A cup of coffee on a sunny terrace.",
        guide=_sample_guide(),
        intent=AssetIntent(campaign="morning-launch"),
    )

    assert result.captions.caption_facebook == payload.caption_facebook
    assert result.captions.caption_instagram == payload.caption_instagram
    assert result.usage.output_tokens == 60
    assert len(models.calls) == 1


def test_config_requires_only_selected_provider_keys() -> None:
    base_kwargs: dict[str, Any] = {
        "database_url": "postgresql+psycopg://app:pass@localhost:5432/db",
        "jwt_secret": SecretStr("super-secret-jwt-key-1234567890"),
        "admin_email": "admin@example.com",
        "admin_password": SecretStr("password123"),
        "postiz_api_key": SecretStr("postiz-key"),
    }

    # Gemini-only works without ANTHROPIC_API_KEY
    cfg_gemini = Settings(
        **base_kwargs,
        analyzer_provider="gemini",
        caption_provider="gemini",
        gemini_api_key=SecretStr("gem-key"),
    )
    bundle = build_ai_providers(cfg_gemini)
    assert isinstance(bundle.analyzer, GeminiClient)
    assert isinstance(bundle.caption_writer, GeminiClient)

    # Missing GEMINI_API_KEY fails when gemini is selected
    with pytest.raises(ValidationError, match="GEMINI_API_KEY"):
        Settings(
            **base_kwargs,
            analyzer_provider="gemini",
            caption_provider="gemini",
            gemini_api_key=None,
        )

    # Claude-only works without GEMINI_API_KEY
    cfg_claude = Settings(
        **base_kwargs,
        analyzer_provider="claude",
        caption_provider="claude",
        anthropic_api_key=SecretStr("sk-ant-key"),
    )
    bundle_claude = build_ai_providers(cfg_claude)
    assert isinstance(bundle_claude.analyzer, ClaudeMediaAnalyzer)
