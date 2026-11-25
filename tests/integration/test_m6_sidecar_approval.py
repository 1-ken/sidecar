from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import httpx
import respx
from sqlalchemy.ext.asyncio import AsyncEngine

from app.auth.service import ensure_admin_user
from app.core.config import Settings, get_settings
from app.core.db import create_session_maker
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
from tests.integration.test_m3_ingest_analysis import FakeDriveClient, FakeVisionAnalyzer
from tests.integration.test_m5_postiz_handoff import RecordingNotifier


@respx.mock
async def test_m6_sidecar_approval_edit_signed_links_reject_fail_and_retry(
    test_settings: Settings,
    db_engine: AsyncEngine,
) -> None:
    sidecar_settings = test_settings.model_copy(update={"approval_mode": "sidecar"})
    fake_drive = FakeDriveClient()
    fake_claude = FakeVisionAnalyzer()
    notifier = RecordingNotifier()

    respx.get(f"{POSTIZ_TEST_BASE_URL}/integrations").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": "fb-int", "name": "FB Page", "identifier": "facebook", "disabled": False},
                {"id": "ig-int", "name": "IG Acct", "identifier": "instagram", "disabled": False},
            ],
        )
    )
    respx.post(f"{POSTIZ_TEST_BASE_URL}/upload").mock(
        return_value=httpx.Response(
            200,
            json={"id": "media-m6", "name": "item.jpg", "path": "/uploads/item.jpg"},
        )
    )

    # First submission attempt fails permanently on IG -> ends in 'failed' -> /retry succeeds!
    fail_ig_once = {"should_fail": True}
    submitted_payloads: list[dict[str, object]] = []

    def _posts_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        submitted_payloads.append(body)
        int_id = body["posts"][0]["integration"]["id"]
        if int_id == "ig-int" and fail_ig_once["should_fail"]:
            fail_ig_once["should_fail"] = False
            return httpx.Response(400, json={"msg": "Simulated IG rejection"})
        return httpx.Response(
            200,
            json=[{"postId": f"scheduled-{int_id}", "integration": int_id}],
        )

    respx.post(f"{POSTIZ_TEST_BASE_URL}/posts").mock(side_effect=_posts_handler)

    postiz = PostizClient(base_url=POSTIZ_TEST_BASE_URL, api_key=TEST_POSTIZ_API_KEY)
    app = create_app(
        sidecar_settings,
        postiz_client=postiz,
        drive_client=fake_drive,
        claude_client=fake_claude,
        notifier=notifier,
    )
    app.dependency_overrides[get_settings] = lambda: sidecar_settings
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
                    "name": "Mombasa Spice",
                    "slug": "mombasa-spice",
                    "guide": {
                        "voice": "vibrant Swahili coast flavours",
                        "banned_words": ["cheap"],
                        "hashtags": {"always": ["#MombasaSpice"], "pool": ["#CoastalFood"]},
                        "emoji_rules": "max 2",
                        "cta_patterns": ["Order today"],
                        "examples": [],
                    },
                    "drive_inbox_folder_id": "inbox-ms",
                    "drive_processed_folder_id": "proc-ms",
                },
            )
            brand_id = brand_resp.json()["id"]
            await client.put(
                f"/api/v1/brands/{brand_id}/channels",
                headers=headers,
                json={
                    "channels": [
                        {"platform": "facebook", "postiz_integration_id": "fb-int"},
                        {"platform": "instagram", "postiz_integration_id": "ig-int"},
                    ]
                },
            )

            # Drop 2 files: Asset A (approved via signed link -> fails IG -> /retry succeeds),
            # Asset B (rejected via API)
            fake_drive.put_file(
                "inbox-ms",
                file_id="spice-a",
                name="promo__Order today__2027-02-01__pilau.jpg",
                mime_type="image/jpeg",
            )
            fake_drive.put_file(
                "inbox-ms",
                file_id="spice-b",
                name="promo__Order today__2027-02-02__biryani.jpg",
                mime_type="image/jpeg",
            )
            await run_ingest_cycle(session_maker, drive=fake_drive)
            await run_process_cycle(
                session_maker,
                drive=fake_drive,
                claude=fake_claude,
                postiz=postiz,
                notifier=notifier,
                settings=sidecar_settings,
            )

            assets = (
                await client.get("/api/v1/assets?status=pending_approval", headers=headers)
            ).json()["items"]
            assert len(assets) == 2
            asset_a_id = next(a["id"] for a in assets if "pilau" in a["filename"])
            asset_b_id = next(a["id"] for a in assets if "biryani" in a["filename"])

            # Edit Asset A Instagram caption while pending_approval
            patch_resp = await client.patch(
                f"/api/v1/assets/{asset_a_id}/captions/instagram",
                headers=headers,
                json={"text": "Edited IG caption: authentic pilau masala #MombasaSpice"},
            )
            assert patch_resp.status_code == 200
            assert "Edited IG caption" in patch_resp.json()["text"]

            # Extract signed approve link sent for Asset A (first notification)
            approve_url = str(notifier.calls[0]["approve_url"])
            token = parse_qs(urlparse(approve_url).query)["token"][0]

            # Consume signed link WITHOUT auth header -> approves & triggers submit!
            # FB succeeds, IG fails on first run -> Asset A lands in 'failed'
            link_resp = await client.get(
                f"/api/v1/approvals/action?token={token}&scheduled_for=2027-02-01T10:00:00Z"
            )
            assert link_resp.status_code == 200
            assert link_resp.json()["status"] == "approved"

            # Replaying the exact same single-use signed link is rejected with 409 CONFLICT!
            replay_resp = await client.get(f"/api/v1/approvals/action?token={token}")
            assert replay_resp.status_code == 409

            detail_failed = (
                await client.get(f"/api/v1/assets/{asset_a_id}", headers=headers)
            ).json()
            assert detail_failed["status"] == "failed"
            assert "Simulated IG rejection" in detail_failed["error"]

            # Editing caption when NOT in pending_approval is rejected (409)
            bad_patch = await client.patch(
                f"/api/v1/assets/{asset_a_id}/captions/facebook",
                headers=headers,
                json={"text": "Illegal edit #MombasaSpice"},
            )
            assert bad_patch.status_code == 409

            # Call POST /assets/{id}/retry -> resumes ONLY missing IG post (FB NOT duplicated!)
            retry_resp = await client.post(
                f"/api/v1/assets/{asset_a_id}/retry",
                headers=headers,
            )
            assert retry_resp.status_code == 202

            detail_ok = (await client.get(f"/api/v1/assets/{asset_a_id}", headers=headers)).json()
            assert detail_ok["status"] == "submitted"
            fb_calls = [
                p
                for p in submitted_payloads
                if p["posts"][0]["integration"]["id"] == "fb-int"  # type: ignore[index]
            ]
            ig_calls = [
                p
                for p in submitted_payloads
                if p["posts"][0]["integration"]["id"] == "ig-int"  # type: ignore[index]
            ]
            # FB was only called ONCE (never duplicated on /retry), IG called twice (fail -> ok)
            assert len(fb_calls) == 1
            assert len(ig_calls) == 2
            assert fb_calls[0]["type"] == "schedule"

            # Reject Asset B via API
            rej_resp = await client.post(
                f"/api/v1/assets/{asset_b_id}/reject",
                headers=headers,
                json={"reason": "Out of focus shot"},
            )
            assert rej_resp.status_code == 200
            detail_b = (await client.get(f"/api/v1/assets/{asset_b_id}", headers=headers)).json()
            assert detail_b["status"] == "rejected"
            assert detail_b["error"] == "Out of focus shot"

    await postiz.aclose()
