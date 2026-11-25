from __future__ import annotations

import httpx
import respx
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.scripts.seed import run_seed
from tests.conftest import POSTIZ_TEST_BASE_URL


async def test_brand_crud_and_seed_idempotency(
    api_client: httpx.AsyncClient,
    auth_headers: dict[str, str],
    test_settings: Settings,
    db_engine: AsyncEngine,
) -> None:
    _ = db_engine
    # Unauthenticated access rejected
    unauth = await api_client.get("/api/v1/brands")
    assert unauth.status_code == 401

    # Seed creates sample brand idempotently
    email1, slug1 = await run_seed(test_settings)
    email2, slug2 = await run_seed(test_settings)
    assert email1 == email2
    assert slug1 == slug2 == "savanna-craft"

    # Create a new brand via API
    create_payload = {
        "name": "Kilimani Coffee",
        "slug": "kilimani-coffee",
        "guide": {
            "voice": "warm, specialty coffee culture, Nairobi mornings",
            "banned_words": ["cheap", "instant"],
            "hashtags": {"always": ["#KilimaniCoffee"], "pool": ["#NairobiCoffee"]},
            "emoji_rules": "max 2 per caption, never in the first line",
            "cta_patterns": ["Visit our cafe", "Order beans via link in bio"],
            "examples": [{"platform": "instagram", "caption": "Fresh roast #KilimaniCoffee"}],
        },
        "drive_inbox_folder_id": "drive-inbox-kc",
        "drive_processed_folder_id": "drive-proc-kc",
    }
    created = await api_client.post(
        "/api/v1/brands",
        headers=auth_headers,
        json=create_payload,
    )
    assert created.status_code == 201
    brand_data = created.json()
    brand_id = brand_data["id"]
    assert brand_data["slug"] == "kilimani-coffee"
    assert brand_data["guide"]["hashtags"]["always"] == ["#KilimaniCoffee"]

    # Duplicate slug returns 409 CONFLICT
    dup = await api_client.post(
        "/api/v1/brands",
        headers=auth_headers,
        json=create_payload,
    )
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "CONFLICT"

    # PATCH updates guide & folder ID
    patched = await api_client.patch(
        f"/api/v1/brands/{brand_id}",
        headers=auth_headers,
        json={"drive_inbox_folder_id": "drive-inbox-updated"},
    )
    assert patched.status_code == 200
    assert patched.json()["drive_inbox_folder_id"] == "drive-inbox-updated"

    # Paginated list returns both seeded + created brands
    listed = await api_client.get("/api/v1/brands?limit=10&offset=0", headers=auth_headers)
    assert listed.status_code == 200
    assert listed.json()["total"] == 2


@respx.mock
async def test_brand_postiz_channel_discovery_and_mapping(
    api_client: httpx.AsyncClient,
    auth_headers: dict[str, str],
) -> None:
    created = await api_client.post(
        "/api/v1/brands",
        headers=auth_headers,
        json={
            "name": "Diani Resort",
            "slug": "diani-resort",
            "guide": {
                "voice": "coastal luxury, relaxed, welcoming",
                "banned_words": ["cheap"],
                "hashtags": {"always": ["#DianiResort"], "pool": ["#DianiBeach"]},
                "emoji_rules": "max 2",
                "cta_patterns": ["Book via link in bio"],
                "examples": [],
            },
            "drive_inbox_folder_id": "inbox-dr",
            "drive_processed_folder_id": "proc-dr",
        },
    )
    brand_id = created.json()["id"]

    respx.get(f"{POSTIZ_TEST_BASE_URL}/integrations").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": "postiz-fb-1",
                    "name": "Diani Resort Page",
                    "identifier": "facebook",
                    "disabled": False,
                    "profile": "dianiresort",
                },
                {
                    "id": "postiz-ig-1",
                    "name": "Diani Resort IG",
                    "identifier": "instagram-standalone",
                    "disabled": False,
                    "profile": "dianiresort.ig",
                },
                {
                    "id": "postiz-x-1",
                    "name": "Diani X",
                    "identifier": "x",
                    "disabled": False,
                },
            ],
        )
    )

    # Discover channels
    disc = await api_client.get(
        f"/api/v1/brands/{brand_id}/postiz-channels",
        headers=auth_headers,
    )
    assert disc.status_code == 200
    items = disc.json()
    assert len(items) == 3
    assert items[0]["supported_platform"] == "facebook"
    assert items[1]["supported_platform"] == "instagram"  # instagram-standalone supported!
    assert items[2]["supported_platform"] is None

    # Mapping wrong platform (X integration as facebook) fails with 422
    bad_map = await api_client.put(
        f"/api/v1/brands/{brand_id}/channels",
        headers=auth_headers,
        json={
            "channels": [
                {"platform": "facebook", "postiz_integration_id": "postiz-x-1"},
            ]
        },
    )
    assert bad_map.status_code == 422
    assert bad_map.json()["error"]["code"] == "VALIDATION_ERROR"

    # Valid mapping saves both Facebook + Instagram channels
    saved = await api_client.put(
        f"/api/v1/brands/{brand_id}/channels",
        headers=auth_headers,
        json={
            "channels": [
                {"platform": "facebook", "postiz_integration_id": "postiz-fb-1"},
                {"platform": "instagram", "postiz_integration_id": "postiz-ig-1"},
            ]
        },
    )
    assert saved.status_code == 200
    assert len(saved.json()) == 2

    # Re-discover reflects currently_mapped=True
    disc_after = await api_client.get(
        f"/api/v1/brands/{brand_id}/postiz-channels",
        headers=auth_headers,
    )
    by_id = {c["id"]: c["currently_mapped"] for c in disc_after.json()}
    assert by_id == {"postiz-fb-1": True, "postiz-ig-1": True, "postiz-x-1": False}
