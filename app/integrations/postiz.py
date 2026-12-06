from __future__ import annotations

import asyncio
import mimetypes
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

# Verified against local postiz-app:
# - apps/backend/src/public-api/routes/v1/public.integrations.controller.ts
# - apps/backend/src/services/auth/public.auth.middleware.ts
# - libraries/nestjs-libraries/src/dtos/posts/create.post.dto.ts
# - libraries/nestjs-libraries/src/dtos/posts/get.posts.dto.ts
# - libraries/nestjs-libraries/src/dtos/posts/providers-settings/facebook.dto.ts
# - libraries/nestjs-libraries/src/dtos/posts/providers-settings/instagram.dto.ts

PostizPostType = Literal["now", "schedule", "draft"]
PostizProviderIdentifier = str


class PostizError(Exception):
    """Base error for Postiz Public API interactions."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class PostizAuthError(PostizError):
    """401 / 403 invalid or unauthorized Postiz API key."""


class PostizRateLimitError(PostizError):
    """429 upstream rate limit or local hourly token-bucket exhaustion."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float = 60.0,
        source: Literal["local_bucket", "upstream_429"] = "local_bucket",
    ) -> None:
        super().__init__(message, status_code=429)
        self.retry_after_seconds = retry_after_seconds
        self.source = source


class PostizTransientError(PostizError):
    """5xx or network/connect failure safe to retry."""


class PostizAmbiguousTimeoutError(PostizTransientError):
    """Read/write timeout on POST /posts whose outcome must be checked via GET /posts."""


class PostizPermanentError(PostizError):
    """4xx validation / permanent rejection that must NOT be retried."""


class PostizCustomerRef(BaseModel):
    id: str
    name: str


class PostizPostingTime(BaseModel):
    model_config = ConfigDict(extra="ignore")

    time: int


class PostizIntegrationItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    identifier: str
    picture: str | None = None
    disabled: bool = False
    profile: str | None = None
    postingTimes: list[PostizPostingTime] = Field(default_factory=list)
    customer: PostizCustomerRef | None = None

    @property
    def mapped_platform(self) -> Literal["facebook", "instagram", "bluesky"] | None:
        if self.identifier == "facebook":
            return "facebook"
        if self.identifier in ("instagram", "instagram-standalone"):
            return "instagram"
        if self.identifier == "bluesky":
            return "bluesky"
        return None


class PostizUploadedMedia(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    path: str
    name: str | None = None


class PostizMediaRef(BaseModel):
    id: str
    path: str


class FacebookSettings(BaseModel):
    """Verified against FacebookDto in postiz-app."""

    model_config = ConfigDict(populate_by_name=True)

    type_discriminator: Literal["facebook"] = Field(default="facebook", alias="__type")
    post_type: Literal["post", "story"] = "post"
    url: str | None = None
    text_format_preset_id: str | None = None
    title: str | None = None
    made_with_ai: bool | None = None


class InstagramCollaborator(BaseModel):
    label: str


class InstagramSettings(BaseModel):
    """Verified against InstagramDto in postiz-app (post_type is @IsDefined())."""

    model_config = ConfigDict(populate_by_name=True)

    type_discriminator: Literal["instagram", "instagram-standalone"] = Field(
        default="instagram",
        alias="__type",
    )
    post_type: Literal["post", "story"] = "post"
    is_trial_reel: bool | None = None
    graduation_strategy: Literal["MANUAL", "SS_PERFORMANCE"] | None = None
    collaborators: list[InstagramCollaborator] | None = None
    made_with_ai: bool | None = None


class BlueskySettings(BaseModel):
    """Verified against Postiz EmptySettings for bluesky (all.providers.settings.ts)."""

    model_config = ConfigDict(populate_by_name=True)

    type_discriminator: Literal["bluesky"] = Field(default="bluesky", alias="__type")


ProviderSettings = Annotated[
    FacebookSettings | InstagramSettings | BlueskySettings,
    Field(discriminator="type_discriminator"),
]


class PostizIntegrationRef(BaseModel):
    id: str


class PostizPostValueItem(BaseModel):
    content: str
    image: list[PostizMediaRef] = Field(default_factory=list)


class PostizChannelPostInput(BaseModel):
    integration: PostizIntegrationRef
    value: list[PostizPostValueItem]
    settings: FacebookSettings | InstagramSettings | BlueskySettings


class PostizTagInput(BaseModel):
    value: str
    label: str


class PostizCreatePostRequest(BaseModel):
    """Verified against CreatePostDto: type, shortLink, date, tags, posts are all @IsDefined()."""

    model_config = ConfigDict(populate_by_name=True)

    type: PostizPostType
    date: str
    shortLink: bool = False
    tags: list[PostizTagInput] = Field(default_factory=list)
    posts: list[PostizChannelPostInput]


class PostizCreatedPostResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    postId: str
    integration: str


class PostizListedPostIntegration(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    providerIdentifier: str | None = None
    name: str | None = None


class PostizListedPost(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    content: str = ""
    publishDate: datetime
    releaseURL: str | None = None
    releaseId: str | None = None
    state: str  # DRAFT | QUEUE | PUBLISHED | ERROR
    error: str | None = None
    group: str | None = None
    integration: PostizListedPostIntegration | None = None


class SlidingHourRateLimiter:
    """Enforces POSTIZ_CREATE_POST_MAX_PER_HOUR on POST /posts calls."""

    def __init__(self, max_per_hour: int, window_seconds: float = 3600.0) -> None:
        self.max_per_hour = max_per_hour
        self.window_seconds = window_seconds
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            cutoff = now - self.window_seconds
            while self._timestamps and self._timestamps[0] <= cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) >= self.max_per_hour:
                retry_after = max(1.0, self.window_seconds - (now - self._timestamps[0]))
                raise PostizRateLimitError(
                    f"Local Postiz create-post limit ({self.max_per_hour}/hr) reached",
                    retry_after_seconds=retry_after,
                    source="local_bucket",
                )
            self._timestamps.append(now)


def _is_non_ambiguous_transient(exc: BaseException) -> bool:
    return isinstance(exc, PostizTransientError) and not isinstance(
        exc, PostizAmbiguousTimeoutError
    )


def _open_binary_file(path: Path) -> BinaryIO:
    return path.open("rb")


def format_postiz_utc(dt: datetime) -> str:
    """Format a datetime as UTC ISO 8601 string accepted by class-validator @IsDateString()."""
    utc_dt = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class PostizClient:
    """Typed async client for the Postiz Public API (/api/public/v1)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        create_post_max_per_hour: int = 30,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": api_key},  # Raw API key, NO Bearer prefix per spec §7.3
            timeout=httpx.Timeout(30.0, connect=5.0, write=60.0),
        )
        self._create_post_limiter = SlidingHourRateLimiter(create_post_max_per_hour)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": self._api_key}

    @staticmethod
    def _raise_for_response(response: httpx.Response) -> None:
        code = response.status_code
        if 200 <= code < 300:
            return

        detail = response.text[:500]
        if code in (401, 403):
            raise PostizAuthError(
                f"Postiz authentication failed ({code}): {detail}",
                status_code=code,
            )
        if code == 429:
            retry_header = response.headers.get("Retry-After", "60")
            try:
                retry_seconds = float(retry_header)
            except ValueError:
                retry_seconds = 60.0
            raise PostizRateLimitError(
                f"Postiz rate limit exceeded (429): {detail}",
                retry_after_seconds=retry_seconds,
                source="upstream_429",
            )
        if code >= 500:
            raise PostizTransientError(
                f"Postiz server error ({code}): {detail}",
                status_code=code,
            )
        raise PostizPermanentError(
            f"Postiz permanent client error ({code}): {detail}",
            status_code=code,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        ambiguous_on_read_timeout: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        url = f"{self.base_url}/{path.lstrip('/')}"
        headers = {**self._headers(), **kwargs.pop("headers", {})}
        try:
            response = await self._client.request(method, url, headers=headers, **kwargs)
        except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
            if ambiguous_on_read_timeout:
                raise PostizAmbiguousTimeoutError(
                    f"Ambiguous timeout calling {method} {path}: {exc}"
                ) from exc
            raise PostizTransientError(f"Timeout calling {method} {path}: {exc}") from exc
        except httpx.HTTPError as exc:
            raise PostizTransientError(f"Transport error calling {method} {path}: {exc}") from exc

        self._raise_for_response(response)
        return response

    async def check_connected(self) -> bool:
        """Probe Postiz reachability & API key validity via GET /is-connected."""
        response = await self._request("GET", "/is-connected")
        data = response.json()
        return bool(isinstance(data, dict) and data.get("connected") is True)

    async def notify_pending_approval(
        self,
        *,
        brand_id: str,
        asset_id: str,
        filename: str,
    ) -> None:
        """Create a Postiz in-app notification for a pending Drive asset."""
        await self._request(
            "POST",
            "/sidecar/pending-approval",
            json={
                "brand_id": brand_id,
                "asset_id": asset_id,
                "filename": filename,
            },
        )

    @retry(
        retry=retry_if_exception(_is_non_ambiguous_transient),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=4.0),
        reraise=True,
    )
    async def list_integrations(self, group: str | None = None) -> list[PostizIntegrationItem]:
        params = {"group": group} if group else None
        response = await self._request("GET", "/integrations", params=params)
        payload = response.json()
        if not isinstance(payload, list):
            raise PostizPermanentError("Unexpected non-list response from GET /integrations")
        return [PostizIntegrationItem.model_validate(item) for item in payload]

    async def get_integration_timeslots(self, integration_id: str) -> list[PostizPostingTime]:
        """Return configured posting time slots (minutes from midnight) for an integration."""
        integrations = await self.list_integrations()
        for item in integrations:
            if item.id == integration_id:
                return list(item.postingTimes)
        raise PostizPermanentError(
            f"Integration '{integration_id}' not found when fetching posting times"
        )

    @retry(
        retry=retry_if_exception(_is_non_ambiguous_transient),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1.0, min=1.0, max=6.0),
        reraise=True,
    )
    async def upload_file(
        self,
        file_path: Path,
        *,
        filename: str | None = None,
        mime_type: str | None = None,
    ) -> PostizUploadedMedia:
        """Stream a local file to POST /upload (multipart field 'file')."""
        upload_name = filename or file_path.name
        detected_mime = (
            mime_type or mimetypes.guess_type(upload_name)[0] or "application/octet-stream"
        )
        handle = await asyncio.to_thread(_open_binary_file, file_path)
        try:
            files = {"file": (upload_name, handle, detected_mime)}
            response = await self._request("POST", "/upload", files=files)
        finally:
            await asyncio.to_thread(handle.close)
        return PostizUploadedMedia.model_validate(response.json())

    @retry(
        retry=retry_if_exception(_is_non_ambiguous_transient),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1.0, min=1.0, max=6.0),
        reraise=True,
    )
    async def upload_from_url(self, url: str) -> PostizUploadedMedia:
        response = await self._request("POST", "/upload-from-url", json={"url": url})
        return PostizUploadedMedia.model_validate(response.json())

    @retry(
        retry=retry_if_exception(_is_non_ambiguous_transient),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=4.0),
        reraise=True,
    )
    async def list_posts(
        self,
        *,
        start_date: datetime,
        end_date: datetime,
        customer: str | None = None,
    ) -> list[PostizListedPost]:
        """List posts via GET /posts?startDate=...&endDate=... (both required in Postiz)."""
        params: dict[str, str] = {
            "startDate": format_postiz_utc(start_date),
            "endDate": format_postiz_utc(end_date),
        }
        if customer:
            params["customer"] = customer
        response = await self._request("GET", "/posts", params=params)
        body = response.json()
        raw_posts = body.get("posts", []) if isinstance(body, dict) else []
        return [PostizListedPost.model_validate(item) for item in raw_posts]

    async def delete_post(self, post_id: str) -> None:
        """Delete a post via DELETE /posts/:id, ignoring 404 already-deleted."""
        try:
            await self._request("DELETE", f"/posts/{post_id}")
        except PostizPermanentError as exc:
            if exc.status_code == 404:
                return
            raise

    @retry(
        retry=retry_if_exception(_is_non_ambiguous_transient),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=0.5, min=0.5, max=4.0),
        reraise=True,
    )
    async def find_slot(self, integration_id: str) -> datetime:
        """Fetch the next free scheduled datetime from Postiz for an integration."""
        response = await self._request("GET", f"/find-slot/{integration_id}")
        data = response.json()
        if not isinstance(data, dict) or "date" not in data:
            raise PostizPermanentError(
                "Unexpected response from GET /find-slot/:id (missing 'date')"
            )
        raw_date = data["date"]
        if not isinstance(raw_date, str) or not raw_date.strip():
            raise PostizPermanentError(
                "Unexpected response from GET /find-slot/:id (empty 'date')"
            )
        try:
            normalized = raw_date.replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise PostizPermanentError(
                f"Invalid date from GET /find-slot/:id: {raw_date}"
            ) from exc
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    async def _post_create_once(
        self,
        request_body: PostizCreatePostRequest,
    ) -> list[PostizCreatedPostResult]:
        await self._create_post_limiter.acquire()
        payload = request_body.model_dump(by_alias=True, exclude_none=True)
        response = await self._request(
            "POST",
            "/posts",
            json=payload,
            ambiguous_on_read_timeout=True,
        )
        raw = response.json()
        if not isinstance(raw, list):
            raise PostizPermanentError("Unexpected non-list response from POST /posts")
        return [PostizCreatedPostResult.model_validate(item) for item in raw]

    async def find_existing_post_in_window(
        self,
        *,
        integration_id: str,
        content: str,
        expected_time: datetime,
        window_minutes: int = 15,
    ) -> PostizListedPost | None:
        """Deduplicate after an ambiguous POST /posts timeout by checking GET /posts."""
        start = expected_time - timedelta(minutes=window_minutes)
        end = expected_time + timedelta(minutes=window_minutes)
        posts = await self.list_posts(start_date=start, end_date=end)
        normalized_target = content.strip()
        for post in posts:
            if (
                post.integration is not None
                and post.integration.id == integration_id
                and post.content.strip() == normalized_target
            ):
                return post
        return None

    async def create_single_platform_post(
        self,
        *,
        post_type: PostizPostType,
        target_date: datetime,
        integration_id: str,
        content: str,
        media: list[PostizMediaRef],
        settings: FacebookSettings | InstagramSettings | BlueskySettings,
        max_attempts: int = 3,
    ) -> str:
        """
        Create one platform post idempotently.
        On ambiguous timeout, checks GET /posts before retrying to prevent double-posting.
        """
        utc_target = (
            target_date.astimezone(UTC) if target_date.tzinfo else target_date.replace(tzinfo=UTC)
        )
        req = PostizCreatePostRequest(
            type=post_type,
            date=format_postiz_utc(utc_target),
            shortLink=False,
            tags=[],
            posts=[
                PostizChannelPostInput(
                    integration=PostizIntegrationRef(id=integration_id),
                    value=[PostizPostValueItem(content=content, image=media)],
                    settings=settings,
                )
            ],
        )

        last_exc: PostizTransientError | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                created = await self._post_create_once(req)
                if not created:
                    raise PostizPermanentError("POST /posts returned empty result list")
                return created[0].postId
            except PostizAmbiguousTimeoutError as exc:
                last_exc = exc
                existing = await self.find_existing_post_in_window(
                    integration_id=integration_id,
                    content=content,
                    expected_time=utc_target,
                )
                if existing is not None:
                    return existing.id
                if attempt < max_attempts:
                    await asyncio.sleep(float(attempt))
            except PostizTransientError as exc:
                last_exc = exc
                if attempt < max_attempts:
                    await asyncio.sleep(float(attempt))

        assert last_exc is not None  # noqa: S101
        raise last_exc
