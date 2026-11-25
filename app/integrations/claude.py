from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast

import anthropic
from anthropic import AsyncAnthropic
from anthropic.types import ImageBlockParam, TextBlockParam
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

ClaudeImageMime = Literal["image/jpeg", "image/png", "image/gif", "image/webp"]

_SUPPORTED_CLAUDE_IMAGE_MIMES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/gif",
        "image/webp",
    }
)


class ClaudeIntegrationError(Exception):
    """Base error for Anthropic Claude calls."""


class ClaudeTransientError(ClaudeIntegrationError):
    """Retryable rate-limit / timeout / 5xx error from Anthropic."""


class ClaudePermanentError(ClaudeIntegrationError):
    """Permanent 4xx / schema / content rejection from Anthropic."""


@dataclass(frozen=True, slots=True)
class ClaudeTokenUsage:
    input_tokens: int
    output_tokens: int
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
        }


@dataclass(frozen=True, slots=True)
class MediaAnalysisResult:
    summary: str
    usage: ClaudeTokenUsage


class VisionAnalyzerGateway(Protocol):
    async def analyze_media(
        self,
        image_paths: list[Path],
        *,
        mime_type: str = "image/jpeg",
        is_video_frames: bool = False,
    ) -> MediaAnalysisResult: ...


_ANALYSIS_PROMPT = (
    "Analyze the provided visual media for a social media marketing team. "
    "Write a concise, factual summary covering:\n"
    "1. Visual content & key subjects/actions\n"
    "2. Mood, lighting, and aesthetic tone\n"
    "3. Products, services, or setting shown\n"
    "4. Exact visible text or signage (if any)\n"
    "5. Language of any visible text."
)


class ClaudeClient:
    """Async Anthropic wrapper for media vision analysis (and structured captioning in M4)."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        client: AsyncAnthropic | None = None,
    ) -> None:
        self.model = model
        self._owns_client = client is None
        self._client = client or AsyncAnthropic(
            api_key=api_key,
            timeout=60.0,
            max_retries=0,  # Managed explicitly via tenacity
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.close()

    @staticmethod
    def _extract_usage(raw_usage: object) -> ClaudeTokenUsage:
        return ClaudeTokenUsage(
            input_tokens=int(getattr(raw_usage, "input_tokens", 0) or 0),
            output_tokens=int(getattr(raw_usage, "output_tokens", 0) or 0),
            cache_creation_input_tokens=int(
                getattr(raw_usage, "cache_creation_input_tokens", 0) or 0
            ),
            cache_read_input_tokens=int(getattr(raw_usage, "cache_read_input_tokens", 0) or 0),
        )

    @retry(
        retry=retry_if_exception_type(ClaudeTransientError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1.0, min=1.0, max=8.0),
        reraise=True,
    )
    async def analyze_media(
        self,
        image_paths: list[Path],
        *,
        mime_type: str = "image/jpeg",
        is_video_frames: bool = False,
    ) -> MediaAnalysisResult:
        if not image_paths:
            raise ClaudePermanentError("analyze_media requires at least one image/frame path")

        normalized_mime = mime_type.strip().lower()
        if normalized_mime not in _SUPPORTED_CLAUDE_IMAGE_MIMES:
            normalized_mime = "image/jpeg"
        typed_mime = cast(ClaudeImageMime, normalized_mime)

        content_blocks: list[ImageBlockParam | TextBlockParam] = []
        for path in image_paths:
            raw_bytes = await asyncio.to_thread(path.read_bytes)
            encoded = base64.standard_b64encode(raw_bytes).decode("ascii")
            content_blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": typed_mime,
                        "data": encoded,
                    },
                }
            )

        context_note = (
            f"These are {len(image_paths)} chronological keyframes sampled from a video.\n\n"
            if is_video_frames
            else ""
        )
        content_blocks.append({"type": "text", "text": f"{context_note}{_ANALYSIS_PROMPT}"})

        try:
            response = await self._client.messages.create(
                model=self.model,
                max_tokens=768,
                messages=[{"role": "user", "content": content_blocks}],
            )
        except (
            anthropic.RateLimitError,
            anthropic.APITimeoutError,
            anthropic.APIConnectionError,
            anthropic.InternalServerError,
        ) as exc:
            raise ClaudeTransientError(
                f"Transient Claude API error during analysis: {exc}"
            ) from exc
        except anthropic.APIError as exc:
            raise ClaudePermanentError(
                f"Permanent Claude API error during analysis: {exc}"
            ) from exc

        text_parts = [block.text for block in response.content if block.type == "text"]
        summary = "\n".join(part.strip() for part in text_parts if part.strip()).strip()
        if not summary:
            raise ClaudePermanentError("Claude returned empty media analysis text")

        return MediaAnalysisResult(
            summary=summary,
            usage=self._extract_usage(response.usage),
        )
