from __future__ import annotations

from dataclasses import dataclass

from app.core.config import Settings
from app.integrations.ai import CaptionWriter, MediaAnalyzer
from app.integrations.claude import ClaudeClient, ClaudeMediaAnalyzer
from app.integrations.gemini import GeminiClient
from app.integrations.media import FfmpegFrameExtractor, VideoFrameExtractor


@dataclass(slots=True)
class AIProviderBundle:
    """Resolved MediaAnalyzer + CaptionWriter pair with unified async cleanup."""

    analyzer: MediaAnalyzer
    caption_writer: CaptionWriter
    claude_client: ClaudeClient | None = None
    gemini_client: GeminiClient | None = None

    async def aclose(self) -> None:
        if self.claude_client is not None:
            await self.claude_client.aclose()
        if self.gemini_client is not None:
            await self.gemini_client.aclose()


def build_ai_providers(
    settings: Settings,
    *,
    frame_extractor: VideoFrameExtractor | None = None,
) -> AIProviderBundle:
    """Instantiate MediaAnalyzer and CaptionWriter according to Settings."""
    claude_client: ClaudeClient | None = None
    gemini_client: GeminiClient | None = None

    if "claude" in (settings.analyzer_provider, settings.caption_provider):
        assert settings.anthropic_api_key is not None  # noqa: S101
        claude_client = ClaudeClient(
            api_key=settings.anthropic_api_key.get_secret_value(),
            model=settings.claude_model,
        )

    if "gemini" in (settings.analyzer_provider, settings.caption_provider):
        assert settings.gemini_api_key is not None  # noqa: S101
        gemini_client = GeminiClient(
            api_key=settings.gemini_api_key.get_secret_value(),
            model=settings.gemini_model,
        )

    analyzer: MediaAnalyzer
    if settings.analyzer_provider == "gemini":
        assert gemini_client is not None  # noqa: S101
        analyzer = gemini_client
    else:
        assert claude_client is not None  # noqa: S101
        analyzer = ClaudeMediaAnalyzer(
            claude_client,
            frame_extractor=frame_extractor or FfmpegFrameExtractor(),
        )

    caption_writer: CaptionWriter
    if settings.caption_provider == "gemini":
        assert gemini_client is not None  # noqa: S101
        caption_writer = gemini_client
    else:
        assert claude_client is not None  # noqa: S101
        caption_writer = claude_client

    return AIProviderBundle(
        analyzer=analyzer,
        caption_writer=caption_writer,
        claude_client=claude_client,
        gemini_client=gemini_client,
    )
