from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from app.assets.intent import AssetIntent
from app.brands.schemas import BrandGuide


class AIIntegrationError(Exception):
    """Base error for AI provider calls (Gemini / Claude)."""


class AITransientError(AIIntegrationError):
    """Retryable rate-limit / timeout / 5xx error from an AI provider."""


class AIPermanentError(AIIntegrationError):
    """Permanent 4xx / schema / content rejection from an AI provider."""


@dataclass(frozen=True, slots=True)
class TokenUsage:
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
    usage: TokenUsage


class GeneratedCaptionsPayload(BaseModel):
    """Structured output schema enforced via constrained decoding."""

    caption_facebook: str = Field(
        ...,
        description="Complete Facebook Page caption adhering strictly to the brand guide.",
    )
    caption_instagram: str = Field(
        ...,
        description="Complete Instagram caption (max 2200 chars) adhering strictly to the brand guide.",
    )


@dataclass(frozen=True, slots=True)
class CaptionGenerationResult:
    captions: GeneratedCaptionsPayload
    usage: TokenUsage


class MediaAnalyzer(Protocol):
    provider_name: str

    async def analyze(
        self,
        media_path: Path,
        *,
        mime_type: str,
        media_type: Literal["image", "video"],
    ) -> MediaAnalysisResult: ...


class CaptionWriter(Protocol):
    provider_name: str

    async def generate_captions(
        self,
        *,
        analysis: str,
        guide: BrandGuide,
        intent: AssetIntent,
        violation_feedback: list[str] | None = None,
    ) -> CaptionGenerationResult: ...


def build_brand_system_prompt(guide: BrandGuide) -> str:
    """Build deterministic system instructions embedding the Brand Guide JSON."""
    guide_json = json.dumps(guide.model_dump(), sort_keys=True, ensure_ascii=False, indent=2)
    return (
        "You are an expert social media copywriter generating platform-tailored captions "
        "for Facebook Page and Instagram.\n"
        "Follow EVERY rule in the Brand Guide JSON below:\n"
        "- Match the specified voice and emoji rules.\n"
        "- NEVER include any word or phrase from banned_words.\n"
        "- ALWAYS include every hashtag listed in hashtags.always in BOTH captions, and "
        "choose relevant tags from hashtags.pool.\n"
        "- Keep Instagram captions well within 2,200 characters and Facebook captions natural.\n\n"
        f"<brand_guide>\n{guide_json}\n</brand_guide>"
    )


def build_caption_user_prompt(
    *,
    analysis: str,
    intent: AssetIntent,
    violation_feedback: list[str] | None = None,
) -> str:
    """Build the user prompt for caption generation from analysis, intent, and feedback."""
    intent_lines: list[str] = []
    if intent.campaign:
        intent_lines.append(f"- Campaign: {intent.campaign}")
    if intent.cta:
        intent_lines.append(f"- Preferred CTA: {intent.cta}")
    if intent.target_date:
        intent_lines.append(f"- Target date: {intent.target_date}")
    intent_section = "\n".join(intent_lines) if intent_lines else "None specified."

    prompt_parts = [
        f"<media_analysis>\n{analysis.strip()}\n</media_analysis>",
        f"<post_intent>\n{intent_section}\n</post_intent>",
        "Generate distinct, engaging Facebook Page and Instagram captions for this asset.",
    ]
    if violation_feedback:
        joined = "\n".join(f"- {item}" for item in violation_feedback)
        prompt_parts.append(
            "<previous_attempt_violations>\n"
            "Your previous draft failed validation. Fix ALL of the following issues:\n"
            f"{joined}\n"
            "</previous_attempt_violations>"
        )
    return "\n\n".join(prompt_parts)
