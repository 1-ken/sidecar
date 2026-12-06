from __future__ import annotations

from pathlib import Path

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine

from app.assets.intent import AssetIntent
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
from tests.conftest import (
    POSTIZ_TEST_BASE_URL,
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    TEST_POSTIZ_API_KEY,
)
from tests.integration.test_m3_ingest_analysis import FakeDriveClient


class ScriptedClaudeGateway:
    """Allows scripting bad->good or always-bad caption outputs to test guardrails & retries."""

    def __init__(self, scripted_outputs: list[GeneratedCaptionsPayload]) -> None:
        self.outputs = list(scripted_outputs)
        self.caption_calls = 0
        self.feedback_seen: list[list[str] | None] = []

    async def analyze_media(
        self,
        image_paths: list[Path],
        *,
        mime_type: str = "image/jpeg",
        is_video_frames: bool = False,
    ) -> MediaAnalysisResult:
        _ = (image_paths, mime_type, is_video_frames)
        return MediaAnalysisResult(
            summary="Artisan woven basket on display in sunny market.",
            usage=ClaudeTokenUsage(input_tokens=300, output_tokens=50),
        )

    async def generate_captions(
        self,
        *,
        analysis: str,
        guide: BrandGuide,
        intent: AssetIntent,
        violation_feedback: list[str] | None = None,
    ) -> CaptionGenerationResult:
        _ = (analysis, guide, intent)
        self.feedback_seen.append(violation_feedback)
        idx = min(self.caption_calls, len(self.outputs) - 1)
        self.caption_calls += 1
        return CaptionGenerationResult(
            captions=self.outputs[idx],
            usage=ClaudeTokenUsage(
                input_tokens=260,
                output_tokens=80,
                cache_creation_input_tokens=180 if self.caption_calls == 1 else 0,
                cache_read_input_tokens=0 if self.caption_calls == 1 else 180,
            ),
        )


async def test_m4_caption_guardrail_retry_regeneration_and_failure_exhaustion(
    test_settings: Settings,
    db_engine: AsyncEngine,
) -> None:
    fake_drive = FakeDriveClient()
    # Attempt 1 contains banned word 'cheap' & lacks hashtag -> Attempt 2 succeeds -> Regenerate v2 succeeds!
    scripted_claude = ScriptedClaudeGateway(
        [
            GeneratedCaptionsPayload(
                caption_facebook="Buy this cheap basket today!",
                caption_instagram="Cheap deal!",
                caption_bluesky="Handwoven beauty #KiondoCo",
            ),
            GeneratedCaptionsPayload(
                caption_facebook="Handwoven market basket crafted for daily errands. DM us #KiondoCo",
                caption_instagram="Handwoven beauty for sunny days ✨ DM us #KiondoCo #Nairobi",
                caption_bluesky="Handwoven beauty #KiondoCo",
            ),
            GeneratedCaptionsPayload(
                caption_facebook="Fresh v2 caption: carry artisan heritage everywhere. DM us #KiondoCo",
                caption_instagram="Carry artisan heritage ✨ DM us #KiondoCo #Kenya",
                caption_bluesky="Handwoven beauty #KiondoCo",
            ),
            # Asset 2: 3 consecutive bad outputs -> must end in 'failed'
            GeneratedCaptionsPayload(
                caption_facebook="cheap basket",
                caption_instagram="cheap basket",
                caption_bluesky="Handwoven beauty #KiondoCo",
            ),
            GeneratedCaptionsPayload(
                caption_facebook="still cheap",
                caption_instagram="still cheap",
                caption_bluesky="Handwoven beauty #KiondoCo",
            ),
            GeneratedCaptionsPayload(
                caption_facebook="cheap again",
                caption_instagram="cheap again",
                caption_bluesky="Handwoven beauty #KiondoCo",
            ),
        ]
    )

    from app.auth.service import ensure_admin_user

    postiz = PostizClient(base_url=POSTIZ_TEST_BASE_URL, api_key=TEST_POSTIZ_API_KEY)
    app = create_app(
        test_settings,
        postiz_client=postiz,
        drive_client=fake_drive,
        claude_client=scripted_claude,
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
                    "name": "Kiondo Co",
                    "slug": "kiondo-co",
                    "guide": {
                        "voice": "authentic Kenyan artisan craft",
                        "banned_words": ["cheap"],
                        "hashtags": {"always": ["#KiondoCo"], "pool": ["#Nairobi", "#Kenya"]},
                        "emoji_rules": "max 2",
                        "cta_patterns": ["DM us"],
                        "examples": [],
                    },
                    "drive_inbox_folder_id": "inbox-kc",
                    "drive_processed_folder_id": "proc-kc",
                },
            )
            assert brand_resp.status_code == 201

            fake_drive.put_file(
                "inbox-kc",
                file_id="basket-1",
                name="craft__DM us__2026-12-05__basket.jpg",
                mime_type="image/jpeg",
            )
            await run_ingest_cycle(session_maker, drive=fake_drive)
            await run_process_cycle(session_maker, drive=fake_drive, claude=scripted_claude)

            # Attempt 1 failed validation, Attempt 2 passed -> 2 Claude caption calls
            assert scripted_claude.caption_calls == 2
            assert scripted_claude.feedback_seen[0] is None
            assert scripted_claude.feedback_seen[1] is not None
            assert any("banned word 'cheap'" in v for v in scripted_claude.feedback_seen[1])

            assets = (await client.get("/api/v1/assets", headers=headers)).json()["items"]
            asset_id = assets[0]["id"]
            detail = (await client.get(f"/api/v1/assets/{asset_id}", headers=headers)).json()
            assert detail["status"] == "pending_approval"
            assert len(detail["captions"]) == 2
            assert {c["version"] for c in detail["captions"]} == {1}
            assert any(ev["kind"] == "claude.caption_usage" for ev in detail["events"])

            # Trigger /regenerate -> creates v2 captions without re-running vision analysis!
            regen = await client.post(f"/api/v1/assets/{asset_id}/regenerate", headers=headers)
            assert regen.status_code == 202

            detail_v2 = (await client.get(f"/api/v1/assets/{asset_id}", headers=headers)).json()
            assert detail_v2["status"] == "pending_approval"
            assert len(detail_v2["captions"]) == 4  # v1 (FB+IG) + v2 (FB+IG)
            v2_texts = [c["text"] for c in detail_v2["captions"] if c["version"] == 2]
            assert len(v2_texts) == 2
            assert any("Fresh v2 caption" in t for t in v2_texts)

            # Asset 2: fails all 3 attempts (initial + 2 regenerations) -> status == 'failed'
            fake_drive.put_file(
                "inbox-kc",
                file_id="basket-bad",
                name="bad_item.jpg",
                mime_type="image/jpeg",
            )
            await run_ingest_cycle(session_maker, drive=fake_drive)
            await run_process_cycle(session_maker, drive=fake_drive, claude=scripted_claude)

            failed_list = (
                await client.get("/api/v1/assets?status=failed", headers=headers)
            ).json()["items"]
            assert len(failed_list) == 1
            assert "Caption validation failed after 3 attempts" in failed_list[0]["error"]

    await postiz.aclose()
