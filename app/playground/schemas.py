from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from app.brands.schemas import BrandGuide


class PlaygroundGenerateResponse(BaseModel):
    """Direct synchronous response for standalone /docs media analysis + captioning."""

    filename: str
    mime_type: str
    media_type: Literal["image", "video"]
    analyzer_provider: str
    caption_provider: str
    analysis: str
    caption_facebook: str
    caption_instagram: str
    caption_bluesky: str
    attempts: int
    guide_used: BrandGuide
    analysis_usage: dict[str, int]
    caption_usage: dict[str, int]
