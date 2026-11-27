from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Literal

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import ValidationError
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from app.assets.intent import AssetIntent
from app.brands.schemas import BrandGuide
from app.integrations.ai import (
    AIPermanentError,
    AITransientError,
    CaptionGenerationResult,
    GeneratedCaptionsPayload,
    MediaAnalysisResult,
    TokenUsage,
    build_brand_system_prompt,
    build_caption_user_prompt,
)

_INLINE_UPLOAD_THRESHOLD_BYTES = 20 * 1024 * 1024
_FILE_POLL_INTERVAL_SECONDS = 2.0
_FILE_POLL_TIMEOUT_SECONDS = 300.0

_GEMINI_ANALYSIS_PROMPT = (
    "Analyze the provided media for a social media marketing team. "
    "Write a concise, factual structured summary covering:\n"
    "1. Content: key subjects, actions, and visual/audio highlights\n"
    "2. Mood: lighting, pacing, and aesthetic tone\n"
    "3. Product: products, services, or setting shown\n"
    "4. Spoken words: key dialogue, voiceover, or audio cues (if video; otherwise 'None')\n"
    "5. On-screen text: exact visible text, captions, or signage (if any)\n"
    "6. Language: language(s) of any spoken words or visible text."
)


def _extract_gemini_usage(raw_usage: object) -> TokenUsage:
    return TokenUsage(
        input_tokens=int(getattr(raw_usage, "prompt_token_count", 0) or 0),
        output_tokens=int(getattr(raw_usage, "candidates_token_count", 0) or 0),
        cache_read_input_tokens=int(getattr(raw_usage, "cached_content_token_count", 0) or 0),
    )


def _file_state_name(file_obj: object) -> str:
    state = getattr(file_obj, "state", None)
    if state is None:
        return ""
    name = getattr(state, "name", None)
    if isinstance(name, str):
        return name.upper()
    return str(state).upper().split(".")[-1]


def _classify_gemini_api_error(exc: genai_errors.APIError, stage: str) -> None:
    code = int(getattr(exc, "code", 0) or 0)
    if code == 429 or code >= 500 or code == 0:
        raise AITransientError(f"Transient Gemini API error during {stage}: {exc}") from exc
    raise AIPermanentError(f"Permanent Gemini API error during {stage}: {exc}") from exc


class GeminiClient:
    """Async Google Gemini wrapper implementing MediaAnalyzer and CaptionWriter."""

    provider_name: str = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        client: Any | None = None,
        poll_interval_seconds: float = _FILE_POLL_INTERVAL_SECONDS,
        poll_timeout_seconds: float = _FILE_POLL_TIMEOUT_SECONDS,
    ) -> None:
        self.model = model
        self._owns_client = client is None
        self._client: Any = (
            client
            if client is not None
            else genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(
                    api_version="v1beta",
                    timeout=60_000,
                    retry_options=types.HttpRetryOptions(attempts=1),
                ),
            )
        )
        self._poll_interval = poll_interval_seconds
        self._poll_timeout = poll_timeout_seconds

    async def aclose(self) -> None:
        if self._owns_client:
            aio_client = getattr(self._client, "aio", None)
            if aio_client is not None and hasattr(aio_client, "aclose"):
                await aio_client.aclose()

    async def _wait_until_file_active(self, file_name: str) -> Any:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._poll_timeout
        while True:
            current = await self._client.aio.files.get(name=file_name)
            state = _file_state_name(current)
            if state == "ACTIVE":
                return current
            if state == "FAILED":
                raise AIPermanentError(
                    f"Gemini File API processing failed for uploaded file '{file_name}'"
                )
            if loop.time() >= deadline:
                raise AITransientError(
                    f"Timed out waiting for Gemini uploaded file '{file_name}' to become ACTIVE"
                )
            await asyncio.sleep(self._poll_interval)

    @retry(
        retry=retry_if_exception_type(AITransientError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1.0, min=1.0, max=8.0),
        reraise=True,
    )
    async def analyze(
        self,
        media_path: Path,
        *,
        mime_type: str,
        media_type: Literal["image", "video"],
    ) -> MediaAnalysisResult:
        file_size = await asyncio.to_thread(lambda: media_path.stat().st_size)
        use_file_api = media_type == "video" or file_size > _INLINE_UPLOAD_THRESHOLD_BYTES

        uploaded_name: str | None = None
        try:
            if use_file_api:
                uploaded = await self._client.aio.files.upload(
                    file=str(media_path),
                    config={"mime_type": mime_type},
                )
                uploaded_name = getattr(uploaded, "name", None)
                if not uploaded_name:
                    raise AIPermanentError("Gemini File API upload returned no file name")
                ready_file = await self._wait_until_file_active(uploaded_name)
                contents: list[Any] = [ready_file, _GEMINI_ANALYSIS_PROMPT]
            else:
                raw_bytes = await asyncio.to_thread(media_path.read_bytes)
                media_part = types.Part.from_bytes(data=raw_bytes, mime_type=mime_type)
                contents = [media_part, _GEMINI_ANALYSIS_PROMPT]

            response = await self._client.aio.models.generate_content(
                model=self.model,
                contents=contents,
            )
        except genai_errors.APIError as exc:
            _classify_gemini_api_error(exc, "analysis")
        except (
            TimeoutError,
            ConnectionError,
            httpx.TimeoutException,
            httpx.TransportError,
        ) as exc:
            raise AITransientError(
                f"Transient Gemini network error during analysis: {exc}"
            ) from exc
        finally:
            if uploaded_name:
                try:
                    await self._client.aio.files.delete(name=uploaded_name)
                except Exception:  # noqa: S110
                    pass

        summary = (getattr(response, "text", None) or "").strip()
        if not summary:
            raise AIPermanentError("Gemini returned empty media analysis text")

        return MediaAnalysisResult(
            summary=summary,
            usage=_extract_gemini_usage(getattr(response, "usage_metadata", None)),
        )

    @retry(
        retry=retry_if_exception_type(AITransientError),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1.0, min=1.0, max=8.0),
        reraise=True,
    )
    async def generate_captions(
        self,
        *,
        analysis: str,
        guide: BrandGuide,
        intent: AssetIntent,
        violation_feedback: list[str] | None = None,
    ) -> CaptionGenerationResult:
        system_instruction = build_brand_system_prompt(guide)
        user_prompt = build_caption_user_prompt(
            analysis=analysis,
            intent=intent,
            violation_feedback=violation_feedback,
        )

        config = types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            response_schema=GeneratedCaptionsPayload,
        )

        try:
            response = await self._client.aio.models.generate_content(
                model=self.model,
                contents=user_prompt,
                config=config,
            )
        except genai_errors.APIError as exc:
            _classify_gemini_api_error(exc, "caption generation")
        except (TimeoutError, ConnectionError, httpx.TimeoutException, httpx.TransportError) as exc:
            raise AITransientError(
                f"Transient Gemini network error during caption generation: {exc}"
            ) from exc

        parsed_obj = getattr(response, "parsed", None)
        if isinstance(parsed_obj, GeneratedCaptionsPayload):
            parsed = parsed_obj
        else:
            raw_text = (getattr(response, "text", None) or "").strip()
            if not raw_text:
                raise AIPermanentError("Gemini returned empty caption generation payload")
            try:
                parsed = GeneratedCaptionsPayload.model_validate_json(raw_text)
            except ValidationError as exc:
                raise AIPermanentError(
                    f"Gemini returned invalid structured caption payload: {exc}"
                ) from exc

        return CaptionGenerationResult(
            captions=parsed,
            usage=_extract_gemini_usage(getattr(response, "usage_metadata", None)),
        )
