from __future__ import annotations

import httpx
import respx

from tests.conftest import (
    POSTIZ_TEST_BASE_URL,
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
)


async def test_health_and_request_id_header(api_client: httpx.AsyncClient) -> None:
    resp = await api_client.get(
        "/api/v1/health",
        headers={"X-Request-ID": "req-custom-001"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert resp.headers["X-Request-ID"] == "req-custom-001"


@respx.mock
async def test_ready_returns_200_when_db_and_postiz_reachable(
    api_client: httpx.AsyncClient,
) -> None:
    respx.get(f"{POSTIZ_TEST_BASE_URL}/is-connected").mock(
        return_value=httpx.Response(200, json={"connected": True})
    )
    resp = await api_client.get("/api/v1/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready", "database": "ok", "postiz": "ok"}


@respx.mock
async def test_ready_returns_503_standard_error_when_postiz_unreachable(
    api_client: httpx.AsyncClient,
) -> None:
    respx.get(f"{POSTIZ_TEST_BASE_URL}/is-connected").mock(
        return_value=httpx.Response(502, text="Bad Gateway")
    )
    resp = await api_client.get("/api/v1/ready")
    assert resp.status_code == 503
    body = resp.json()
    assert body["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert body["error"]["details"]["component"] == "postiz"


async def test_admin_login_and_error_shape(api_client: httpx.AsyncClient) -> None:
    bad = await api_client.post(
        "/api/v1/auth/login",
        json={"email": TEST_ADMIN_EMAIL, "password": "wrong-password"},
    )
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "UNAUTHORIZED"

    good = await api_client.post(
        "/api/v1/auth/login",
        json={"email": TEST_ADMIN_EMAIL, "password": TEST_ADMIN_PASSWORD},
    )
    assert good.status_code == 200
    payload = good.json()
    assert payload["token_type"] == "bearer"
    assert len(payload["access_token"]) > 20
