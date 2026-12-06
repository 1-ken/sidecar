from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from app.assets.intent import AssetIntent
from app.brands.schemas import BrandGuide
from app.core.config import Settings
from app.core.db import create_session_maker
from app.integrations.claude import (
    CaptionGenerationResult,
    ClaudeTokenUsage,
    GeneratedCaptionsPayload,
    MediaAnalysisResult,
)
from app.integrations.drive import DriveRemoteFile
from app.worker.jobs.ingest import run_ingest_cycle
from app.worker.jobs.process import run_process_cycle
from tests.conftest import (
    POSTIZ_TEST_BASE_URL,
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    TEST_POSTIZ_API_KEY,
)


class FakeDriveClient:
    """In-memory Google Drive test double (never touches live Google APIs)."""

    def __init__(self) -> None:
        self.folders: dict[str, list[DriveRemoteFile]] = {}
        self.payloads: dict[str, bytes] = {}
        self.moves: list[tuple[str, str, str]] = []

    def put_file(
        self,
        folder_id: str,
        *,
        file_id: str,
        name: str,
        mime_type: str,
        data: bytes = b"\xff\xd8\xff\xe0fake-jpeg-bytes",
    ) -> None:
        self.folders.setdefault(folder_id, []).append(
            DriveRemoteFile(
                id=file_id,
                name=name,
                mime_type=mime_type,
                size_bytes=len(data),
            )
        )
        self.payloads[file_id] = data

    async def list_folder_media(self, folder_id: str) -> list[DriveRemoteFile]:
        return list(self.folders.get(folder_id, []))

    async def download_to_path(self, file_id: str, destination: Path) -> int:
        content = self.payloads[file_id]
        await asyncio.to_thread(destination.write_bytes, content)
        return len(content)

    async def move_file(
        self,
        file_id: str,
        *,
        from_folder_id: str,
        to_folder_id: str,
    ) -> None:
        src_list = self.folders.get(from_folder_id, [])
        moved_item: DriveRemoteFile | None = None
        remaining: list[DriveRemoteFile] = []
        for item in src_list:
            if item.id == file_id:
                moved_item = item
            else:
                remaining.append(item)
        self.folders[from_folder_id] = remaining
        if moved_item is not None:
            self.folders.setdefault(to_folder_id, []).append(moved_item)
            self.moves.append((file_id, from_folder_id, to_folder_id))


class FakeVisionAnalyzer:
    def __init__(self) -> None:
        self.calls: int = 0

    async def analyze_media(
        self,
        image_paths: list[Path],
        *,
        mime_type: str = "image/jpeg",
        is_video_frames: bool = False,
    ) -> MediaAnalysisResult:
        _ = (mime_type, is_video_frames)
        assert len(image_paths) >= 1
        assert await asyncio.to_thread(image_paths[0].is_file)
        self.calls += 1
        return MediaAnalysisResult(
            summary="Handcrafted brown leather tote bag on a wooden table, warm natural sunlight, no text.",
            usage=ClaudeTokenUsage(input_tokens=410, output_tokens=62),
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
        tags = " ".join(guide.hashtags.always) or "#Brand"
        return CaptionGenerationResult(
            captions=GeneratedCaptionsPayload(
                caption_facebook=f"Handcrafted leather tote built for Nairobi days. DM us to order {tags}",
                caption_instagram=f"Built for Nairobi hustle. DM us to order {tags} #Nairobi",
                caption_bluesky="Handcrafted for Nairobi #SavannaCraft",
            ),
            usage=ClaudeTokenUsage(
                input_tokens=320,
                output_tokens=95,
                cache_read_input_tokens=240,
            ),
        )


async def test_m3_drive_ingest_vision_analysis_move_and_idempotency(
    test_settings: Settings,
    db_engine: AsyncEngine,
) -> None:
    fake_drive = FakeDriveClient()
    fake_claude = FakeVisionAnalyzer()

    from app.auth.service import ensure_admin_user
    from app.core.config import get_settings
    from app.integrations.postiz import PostizClient
    from app.main import create_app

    postiz = PostizClient(
        base_url=POSTIZ_TEST_BASE_URL,
        api_key=TEST_POSTIZ_API_KEY,
    )
    app = create_app(
        test_settings,
        postiz_client=postiz,
        drive_client=fake_drive,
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
                    "name": "Savanna Bags",
                    "slug": "savanna-bags",
                    "guide": {
                        "voice": "friendly Kenyan craft",
                        "banned_words": ["cheap"],
                        "hashtags": {"always": ["#SavannaBags"], "pool": ["#Nairobi"]},
                        "emoji_rules": "max 2",
                        "cta_patterns": ["DM us to order"],
                        "examples": [],
                    },
                    "drive_inbox_folder_id": "inbox-sb",
                    "drive_processed_folder_id": "processed-sb",
                },
            )
            assert brand_resp.status_code == 201
            brand_id = brand_resp.json()["id"]

            # Drop an image in Inbox
            fake_drive.put_file(
                "inbox-sb",
                file_id="drive-img-001",
                name="holiday__DM us to order__2026-12-10__leather_tote.jpg",
                mime_type="image/jpeg",
            )

            # First ingest + re-run ingest BEFORE moving -> zero duplicates!
            count_first = await run_ingest_cycle(session_maker, drive=fake_drive)
            count_second = await run_ingest_cycle(session_maker, drive=fake_drive)
            assert count_first == 1
            assert count_second == 0

            # Manual API trigger returns 202 Accepted
            trig = await client.post("/api/v1/ingest/run", headers=headers)
            assert trig.status_code == 202

            # Process job analyzes image and moves it to Processed
            processed_count = await run_process_cycle(
                session_maker,
                drive=fake_drive,
                claude=fake_claude,
            )
            assert processed_count == 1
            assert fake_claude.calls == 1
            assert fake_drive.moves == [("drive-img-001", "inbox-sb", "processed-sb")]
            assert fake_drive.folders["inbox-sb"] == []
            assert len(fake_drive.folders["processed-sb"]) == 1

            # Re-running ingest & process after completion is a no-op
            assert await run_ingest_cycle(session_maker, drive=fake_drive) == 0
            assert await run_process_cycle(session_maker, drive=fake_drive, claude=fake_claude) == 0
            assert fake_claude.calls == 1

            # Verify /assets list and /assets/{id} detail + /events
            assets_resp = await client.get(
                f"/api/v1/assets?brand_id={brand_id}",
                headers=headers,
            )
            assert assets_resp.status_code == 200
            items = assets_resp.json()["items"]
            assert len(items) == 1
            asset_id = items[0]["id"]
            assert items[0]["intent"]["campaign"] == "holiday"
            assert items[0]["intent"]["target_date"] == "2026-12-10"

            detail_resp = await client.get(f"/api/v1/assets/{asset_id}", headers=headers)
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            assert "leather tote bag" in detail["analysis"]
            event_kinds = {ev["kind"] for ev in detail["events"]}
            assert {"asset.ingested", "asset.analyzed", "drive.moved_to_processed"} <= event_kinds

            events_resp = await client.get("/api/v1/events?limit=20", headers=headers)
            assert events_resp.status_code == 200
            assert events_resp.json()["total"] >= 3

    await postiz.aclose()
