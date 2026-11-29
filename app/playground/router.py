from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, UploadFile, status

from app.core.deps import (
    CaptionWriterDep,
    CurrentSettings,
    DBSession,
    MediaAnalyzerDep,
    PlaygroundUser,
)
from app.playground.schemas import PlaygroundGenerateResponse
from app.playground.service import run_playground_generation

router = APIRouter(prefix="/playground", tags=["playground"])


@router.post(
    "/generate",
    response_model=PlaygroundGenerateResponse,
    status_code=status.HTTP_200_OK,
    summary="Upload an image or video and generate captions immediately",
)
async def playground_generate_route(
    _user: PlaygroundUser,
    session: DBSession,
    analyzer: MediaAnalyzerDep,
    caption_writer: CaptionWriterDep,
    settings: CurrentSettings,
    file: Annotated[
        UploadFile,
        File(description="Image (JPEG, PNG, WebP) or video (MP4, MOV) file to analyze"),
    ],
    brand_id: Annotated[
        str | None,
        Form(description="Optional saved Brand UUID; leave blank to use default/custom guide"),
    ] = None,
    voice: Annotated[
        str | None,
        Form(description="Optional brand voice (e.g. 'friendly Kenyan English with light Sheng')"),
    ] = None,
    hashtags_always: Annotated[
        str | None,
        Form(description="Optional comma-separated required hashtags (e.g. '#MyBrand')"),
    ] = None,
    hashtags_pool: Annotated[
        str | None,
        Form(description="Optional comma-separated hashtag pool (e.g. '#Nairobi,#Kenya')"),
    ] = None,
    banned_words: Annotated[
        str | None,
        Form(description="Optional comma-separated banned words (e.g. 'cheap,guaranteed')"),
    ] = None,
    emoji_rules: Annotated[
        str | None,
        Form(description="Optional emoji guideline (e.g. 'max 2 emojis')"),
    ] = None,
    campaign: Annotated[
        str | None,
        Form(description="Optional campaign name or topic"),
    ] = None,
    cta: Annotated[
        str | None,
        Form(description="Optional call-to-action (e.g. 'DM us to order')"),
    ] = None,
) -> PlaygroundGenerateResponse:
    return await run_playground_generation(
        session,
        upload=file,
        analyzer=analyzer,
        caption_writer=caption_writer,
        settings=settings,
        brand_id_raw=brand_id,
        voice=voice,
        hashtags_always=hashtags_always,
        hashtags_pool=hashtags_pool,
        banned_words=banned_words,
        emoji_rules=emoji_rules,
        campaign=campaign,
        cta=cta,
    )
