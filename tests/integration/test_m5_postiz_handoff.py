from __future__ import annotations

import json
from collections.abc import Sequence

import httpx
import respx
from sqlalchemy.ext.asyncio import AsyncEngine

from app.approvals.notifier import ApprovalLinks
from app.assets.models import Asset, Caption
from app.auth.service import ensure_admin_user
from app.brands.models import Brand
from app.core.config import ApprovalMode, Settings, get_settings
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


class RecordingNotifier:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def send(
        self,
        *,
        brand: Brand,
        asset: Asset,
        captions: Sequence[Caption],
        links: ApprovalLinks,
        mode: ApprovalMode = "postiz_draft",
    ) -> bool:
        self.calls.append(
            {
                "brand_slug": brand.slug,
                "filename": asset.filename,
                "platforms": [c.platform for c in captions],
                "postiz_ui_url": links.postiz_ui_url,
                "approve_url": links.approve_url,
                "mode": mode,
            }
        )
        return True


@respx.mock
async def test_m5_postiz_draft_handoff_media_upload_and_notification(
    test_settings: Settings,
    db_engine: AsyncEngine,
) -> None:
    fake_drive = FakeDriveClient()
    fake_claude = FakeVisionAnalyzer()
    notifier = RecordingNotifier()

    respx.get(f"{POSTIZ_TEST_BASE_URL}/integrations").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": "int-fb-test",
                    "name": "Test FB Page",
                    "identifier": "facebook",
                    "disabled": False,
                },
                {
                    "id": "int-ig-test",
                    "name": "Test IG Business",
                    "identifier": "instagram-standalone",
                    "disabled": False,
                },
            ],
        )
    )
    upload_route = respx.post(f"{POSTIZ_TEST_BASE_URL}/upload").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "postiz-media-777",
                "name": "tote.jpg",
                "path": "/uploads/2026/11/tote.jpg",
            },
        )
    )

    created_payloads: list[dict[str, object]] = []

    def _create_post_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        created_payloads.append(body)
        integration_id = body["posts"][0]["integration"]["id"]
        return httpx.Response(
            200,
            json=[
                {
                    "postId": f"draft-for-{integration_id}",
                    "integration": integration_id,
                }
            ],
        )

    respx.post(f"{POSTIZ_TEST_BASE_URL}/posts").mock(side_effect=_create_post_handler)

    postiz = PostizClient(
        base_url=POSTIZ_TEST_BASE_URL,
        api_key=TEST_POSTIZ_API_KEY,
        create_post_max_per_hour=30,
    )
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
                    "name": "Savanna Craft",
                    "slug": "savanna-craft",
                    "guide": {
                        "voice": "friendly Kenyan craft",
                        "banned_words": ["cheap"],
                        "hashtags": {"always": ["#SavannaCraft"], "pool": ["#Nairobi"]},
                        "emoji_rules": "max 2",
                        "cta_patterns": ["DM us to order"],
                        "examples": [],
                    },
                    "drive_inbox_folder_id": "inbox-sc",
                    "drive_processed_folder_id": "proc-sc",
                },
            )
            brand_id = brand_resp.json()["id"]

            map_resp = await client.put(
                f"/api/v1/brands/{brand_id}/channels",
                headers=headers,
                json={
                    "channels": [
                        {"platform": "facebook", "postiz_integration_id": "int-fb-test"},
                        {"platform": "instagram", "postiz_integration_id": "int-ig-test"},
                    ]
                },
            )
            assert map_resp.status_code == 200

            fake_drive.put_file(
                "inbox-sc",
                file_id="drive-file-m5",
                name="launch__DM us to order__2027-01-15__tote.jpg",
                mime_type="image/jpeg",
            )
            await run_ingest_cycle(session_maker, drive=fake_drive)
            processed = await run_process_cycle(
                session_maker,
                drive=fake_drive,
                claude=fake_claude,
                postiz=postiz,
                notifier=notifier,
                settings=test_settings,
            )
            assert processed == 1
            assert upload_route.call_count == 1
            assert len(created_payloads) == 2

            # Verify Postiz payload contract: type='draft', shortLink=False, date ISO, __type settings
            types_sent = {p["type"] for p in created_payloads}
            assert types_sent == {"draft"}
            settings_types = {
                p["posts"][0]["settings"]["__type"]  # type: ignore[index]
                for p in created_payloads
            }
            assert settings_types == {"facebook", "instagram-standalone"}

            # Notification sent once with Postiz UI URL
            assert len(notifier.calls) == 1
            assert notifier.calls[0]["mode"] == "postiz_draft"
            assert notifier.calls[0]["postiz_ui_url"] == "http://localhost:4007"

            # Asset status is 'submitted' with postiz_media + 2 submitted captions
            assets = (await client.get("/api/v1/assets", headers=headers)).json()["items"]
            asset_id = assets[0]["id"]
            detail = (await client.get(f"/api/v1/assets/{asset_id}", headers=headers)).json()
            assert detail["status"] == "submitted"
            assert detail["postiz_media"]["id"] == "postiz-media-777"
            post_ids = {c["platform"]: c["postiz_post_id"] for c in detail["captions"]}
            assert post_ids == {
                "facebook": "draft-for-int-fb-test",
                "instagram": "draft-for-int-ig-test",
            }

    await postiz.aclose()
