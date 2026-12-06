from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import respx
from sqlalchemy.ext.asyncio import AsyncEngine

from app.assets.intent import AssetIntent
from app.auth.service import ensure_admin_user
from app.brands.schemas import BrandGuide
from app.core.config import Settings, get_settings
from app.core.db import create_session_maker
from app.integrations.claude import (
    CaptionGenerationResult,
    ClaudeTokenUsage,
    GeneratedCaptionsPayload,
    MediaAnalysisResult,
)
from app.integrations.postiz import PostizClient
from app.main import create_app
from app.worker.jobs.ingest import run_ingest_cycle
from app.worker.jobs.process import run_process_cycle
from app.worker.jobs.sync import run_sync_cycle
from tests.conftest import (
    POSTIZ_TEST_BASE_URL,
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    TEST_POSTIZ_API_KEY,
)
from tests.integration.test_m3_ingest_analysis import FakeDriveClient
from tests.integration.test_m5_postiz_handoff import RecordingNotifier


class FakeFrameExtractor:
    def __init__(self) -> None:
        self.extracted_counts: list[int] = []

    async def extract_frames(
        self,
        video_path: Path,
        output_dir: Path,
        *,
        num_frames: int = 5,
    ) -> list[Path]:
        assert await asyncio.to_thread(video_path.is_file)
        await asyncio.to_thread(output_dir.mkdir, parents=True, exist_ok=True)
        paths: list[Path] = []
        for idx in range(1, num_frames + 1):
            frame_file = output_dir / f"frame_{idx:02d}.jpg"
            await asyncio.to_thread(frame_file.write_bytes, b"\xff\xd8\xff\xe0keyframe")
            paths.append(frame_file)
        self.extracted_counts.append(len(paths))
        return paths


class VideoAwareClaudeFake:
    def __init__(self) -> None:
        self.last_frame_count = 0
        self.last_is_video = False

    async def analyze_media(
        self,
        image_paths: list[Path],
        *,
        mime_type: str = "image/jpeg",
        is_video_frames: bool = False,
    ) -> MediaAnalysisResult:
        _ = mime_type
        self.last_frame_count = len(image_paths)
        self.last_is_video = is_video_frames
        return MediaAnalysisResult(
            summary="Artisan pouring fresh Kenyan roast coffee in slow motion, warm cafe lighting.",
            usage=ClaudeTokenUsage(input_tokens=920, output_tokens=75),
        )

    async def generate_captions(
        self,
        *,
        analysis: str,
        guide: BrandGuide,
        intent: AssetIntent,
        violation_feedback: list[str] | None = None,
    ) -> CaptionGenerationResult:
        _ = (analysis, intent, violation_feedback)
        tag = guide.hashtags.always[0]
        return CaptionGenerationResult(
            captions=GeneratedCaptionsPayload(
                caption_facebook=f"Watch the morning pour at our Nairobi roastery. Visit today {tag}",
                caption_instagram=f"Slow-motion morning pour ✨ Visit today {tag} #Nairobi",
                caption_bluesky="Handcrafted for Nairobi #SavannaCraft",
            ),
            usage=ClaudeTokenUsage(input_tokens=300, output_tokens=90),
        )


@respx.mock
async def test_m7_video_end_to_end_and_postiz_sync_outcomes(
    test_settings: Settings,
    db_engine: AsyncEngine,
) -> None:
    fake_drive = FakeDriveClient()
    fake_claude = VideoAwareClaudeFake()
    fake_extractor = FakeFrameExtractor()
    notifier = RecordingNotifier()

    respx.get(f"{POSTIZ_TEST_BASE_URL}/integrations").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": "fb-v", "name": "Roastery FB", "identifier": "facebook", "disabled": False},
                {"id": "ig-v", "name": "Roastery IG", "identifier": "instagram", "disabled": False},
            ],
        )
    )
    respx.post(f"{POSTIZ_TEST_BASE_URL}/upload").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "vid-media-1",
                "name": "pour.mp4",
                "path": "/uploads/2026/11/pour.mp4",
            },
        )
    )

    created_posts: list[dict[str, Any]] = []

    def _create_post(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        created_posts.append(body)
        int_id = body["posts"][0]["integration"]["id"]
        return httpx.Response(200, json=[{"postId": f"vid-post-{int_id}", "integration": int_id}])

    respx.post(f"{POSTIZ_TEST_BASE_URL}/posts").mock(side_effect=_create_post)

    # First sync: FB PUBLISHED, IG still QUEUE; Second sync: IG transitions to ERROR
    sync_phase = {"step": 1}

    def _get_posts(_request: httpx.Request) -> httpx.Response:
        if sync_phase["step"] == 1:
            return httpx.Response(
                200,
                json={
                    "posts": [
                        {
                            "id": "vid-post-fb-v",
                            "content": "Watch the morning pour",
                            "publishDate": "2027-03-01T09:00:00.000Z",
                            "releaseURL": "https://facebook.com/posts/12345",
                            "releaseId": "fb_12345",
                            "state": "PUBLISHED",
                            "error": None,
                            "integration": {"id": "fb-v", "providerIdentifier": "facebook"},
                        },
                        {
                            "id": "vid-post-ig-v",
                            "content": "Slow-motion morning pour",
                            "publishDate": "2027-03-01T09:00:00.000Z",
                            "releaseURL": None,
                            "releaseId": None,
                            "state": "QUEUE",
                            "error": None,
                            "integration": {"id": "ig-v", "providerIdentifier": "instagram"},
                        },
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "posts": [
                    {
                        "id": "vid-post-fb-v",
                        "content": "Watch the morning pour",
                        "publishDate": "2027-03-01T09:00:00.000Z",
                        "releaseURL": "https://facebook.com/posts/12345",
                        "releaseId": "fb_12345",
                        "state": "PUBLISHED",
                        "error": None,
                        "integration": {"id": "fb-v", "providerIdentifier": "facebook"},
                    },
                    {
                        "id": "vid-post-ig-v",
                        "content": "Slow-motion morning pour",
                        "publishDate": "2027-03-01T09:00:00.000Z",
                        "releaseURL": None,
                        "releaseId": None,
                        "state": "ERROR",
                        "error": "Instagram video aspect ratio rejected",
                        "integration": {"id": "ig-v", "providerIdentifier": "instagram"},
                    },
                ]
            },
        )

    respx.get(f"{POSTIZ_TEST_BASE_URL}/posts").mock(side_effect=_get_posts)

    postiz = PostizClient(base_url=POSTIZ_TEST_BASE_URL, api_key=TEST_POSTIZ_API_KEY)
    app = create_app(
        test_settings,
        postiz_client=postiz,
        drive_client=fake_drive,
        claude_client=fake_claude,
        notifier=notifier,
    )
    app.dependency_overrides[get_settings] = lambda: test_settings
    session_maker = create_session_maker(db_engine)

    async with app.router.lifespan_context(app):
        async with session_maker() as session:
            await ensure_admin_user(
                session,
                email=TEST_ADMIN_EMAIL,
                plain_password=TEST_ADMIN_PASSWORD,
            )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            login = await client.post(
                "/api/v1/auth/login",
                json={"email": TEST_ADMIN_EMAIL, "password": TEST_ADMIN_PASSWORD},
            )
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

            brand_resp = await client.post(
                "/api/v1/brands",
                headers=headers,
                json={
                    "name": "Nairobi Roasters",
                    "slug": "nairobi-roasters",
                    "guide": {
                        "voice": "craft specialty coffee",
                        "banned_words": ["cheap"],
                        "hashtags": {"always": ["#NairobiRoasters"], "pool": ["#Nairobi"]},
                        "emoji_rules": "max 2",
                        "cta_patterns": ["Visit today"],
                        "examples": [],
                    },
                    "drive_inbox_folder_id": "inbox-nr",
                    "drive_processed_folder_id": "proc-nr",
                },
            )
            brand_id = brand_resp.json()["id"]
            await client.put(
                f"/api/v1/brands/{brand_id}/channels",
                headers=headers,
                json={
                    "channels": [
                        {"platform": "facebook", "postiz_integration_id": "fb-v"},
                        {"platform": "instagram", "postiz_integration_id": "ig-v"},
                    ]
                },
            )

            # Drop an MP4 video in Drive Inbox
            fake_drive.put_file(
                "inbox-nr",
                file_id="video-001",
                name="roast__Visit today__2027-03-01__pour.mp4",
                mime_type="video/mp4",
                data=b"\x00\x00\x00\x18ftypmp42fake-mp4-stream",
            )
            await run_ingest_cycle(session_maker, drive=fake_drive)
            await run_process_cycle(
                session_maker,
                drive=fake_drive,
                claude=fake_claude,
                postiz=postiz,
                notifier=notifier,
                settings=test_settings,
                frame_extractor=fake_extractor,
            )

            # 5 frames were extracted and passed to Claude with is_video_frames=True!
            assert fake_extractor.extracted_counts == [5]
            assert fake_claude.last_frame_count == 5
            assert fake_claude.last_is_video is True

            # Facebook video post settings carried the video title
            fb_payload = next(
                p for p in created_posts if p["posts"][0]["integration"]["id"] == "fb-v"
            )
            assert (
                fb_payload["posts"][0]["settings"]["title"]
                == "roast__Visit today__2027-03-01__pour.mp4"
            )

            assets = (await client.get("/api/v1/assets", headers=headers)).json()["items"]
            asset_id = assets[0]["id"]
            assert assets[0]["media_type"] == "video"
            assert assets[0]["status"] == "submitted"

            # Sync cycle 1: records FB PUBLISHED once; re-running sync cycle 1 is idempotent (0 duplicates)!
            recorded_1 = await run_sync_cycle(session_maker, postiz=postiz)
            recorded_1_dup = await run_sync_cycle(session_maker, postiz=postiz)
            assert recorded_1 == 1
            assert recorded_1_dup == 0

            # Sync cycle 2: IG reports ERROR -> caption + asset transition to 'failed' with readable error
            sync_phase["step"] = 2
            recorded_2 = await run_sync_cycle(session_maker, postiz=postiz)
            assert recorded_2 == 1

            detail = (await client.get(f"/api/v1/assets/{asset_id}", headers=headers)).json()
            assert detail["status"] == "failed"
            assert "Instagram video aspect ratio rejected" in detail["error"]
            sync_kinds = {ev["kind"] for ev in detail["events"]}
            assert {"postiz.sync_published", "postiz.sync_failed"} <= sync_kinds

    await postiz.aclose()
