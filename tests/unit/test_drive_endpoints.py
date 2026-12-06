from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.deps import get_db_session
from app.drive.service import _probe_brand_folders
from app.integrations.ai import (
    CaptionGenerationResult,
    GeneratedCaptionsPayload,
    MediaAnalysisResult,
    TokenUsage,
)
from app.integrations.drive import (
    DriveRemoteFile,
    DriveTransientError,
    GoogleDriveClient,
    _map_transport_error,
    extract_drive_folder_id,
    inspect_drive_credentials_file,
    is_placeholder_folder_id,
)
from app.main import create_app


class _StubDriveGateway:
    def __init__(self, files_by_folder: dict[str, list[DriveRemoteFile]] | None = None) -> None:
        self.files_by_folder = files_by_folder or {}
        self.moved: list[tuple[str, str, str]] = []

    async def list_folder_media(self, folder_id: str) -> list[DriveRemoteFile]:
        return list(self.files_by_folder.get(folder_id, []))

    async def download_to_path(self, file_id: str, destination: Path) -> int:
        _ = file_id
        data = b"\xff\xd8\xff\xe0fake-jpeg"
        await asyncio.to_thread(destination.write_bytes, data)
        return len(data)

    async def move_file(
        self,
        file_id: str,
        *,
        from_folder_id: str,
        to_folder_id: str,
    ) -> None:
        self.moved.append((file_id, from_folder_id, to_folder_id))


class _DummyAI:
    provider_name: str = "gemini"

    async def analyze(
        self,
        media_path: Path,
        *,
        mime_type: str,
        media_type: str,
    ) -> MediaAnalysisResult:
        _ = (media_path, mime_type, media_type)
        return MediaAnalysisResult(
            summary="Leather tote bag",
            usage=TokenUsage(input_tokens=100, output_tokens=30),
        )

    async def generate_captions(self, **kwargs: object) -> CaptionGenerationResult:
        _ = kwargs
        return CaptionGenerationResult(
            captions=GeneratedCaptionsPayload(
                caption_facebook="Handcrafted tote #SavannaCraft",
                caption_instagram="Handcrafted tote #SavannaCraft #Nairobi",
                caption_bluesky="Handcrafted for Nairobi #SavannaCraft",
            ),
            usage=TokenUsage(input_tokens=150, output_tokens=40),
        )


def test_map_transport_error_wraps_connection_refused() -> None:
    mapped = _map_transport_error(
        ConnectionRefusedError(111, "Connection refused"),
        "list_folder_media",
    )
    assert isinstance(mapped, DriveTransientError)
    assert "transport error" in str(mapped)
    assert "list_folder_media" in str(mapped)


def test_list_folder_sync_maps_connection_refused_to_transient(
    tmp_path: Path,
) -> None:
    cred_file = tmp_path / "google.json"
    cred_file.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "demo",
                "client_email": "bot@demo.iam.gserviceaccount.com",
            }
        ),
        encoding="utf-8",
    )
    client = GoogleDriveClient(credentials_file=str(cred_file))

    class _BoomService:
        def files(self) -> object:
            return self

        def list(self, **_kwargs: object) -> object:
            return self

        def execute(self) -> object:
            raise ConnectionRefusedError(111, "Connection refused")

    with (
        patch.object(client, "_build_service", return_value=_BoomService()),
        pytest.raises(DriveTransientError, match="transport error"),
    ):
        client._list_folder_sync("1InboxId")


async def test_probe_brand_folders_soft_fails_on_connection_refused() -> None:
    class _RefusedDrive:
        async def list_folder_media(self, folder_id: str) -> list[DriveRemoteFile]:
            _ = folder_id
            raise ConnectionRefusedError(111, "Connection refused")

    inbox_ok, inbox_count, proc_ok, err = await _probe_brand_folders(
        _RefusedDrive(),  # type: ignore[arg-type]
        inbox_folder_id="1InboxId",
        processed_folder_id="1ProcessedId",
    )
    assert inbox_ok is False
    assert inbox_count is None
    assert proc_ok is False
    assert err is not None
    assert "Inbox folder check failed" in err
    assert "Connection refused" in err


async def test_drive_status_soft_fails_when_list_raises_transient(
    tmp_path: Path,
) -> None:
    cred_file = tmp_path / "google.json"
    cred_file.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "social-proj",
                "client_email": "drive-sa@social-proj.iam.gserviceaccount.com",
            }
        ),
        encoding="utf-8",
    )
    cfg = Settings(
        app_env="dev",
        log_level="WARNING",
        database_url="postgresql+psycopg://app:pw@localhost:5432/sidecar",
        jwt_secret=SecretStr("drive-test-jwt-secret-key-at-least-32chars"),
        admin_email="admin@example.com",
        admin_password=SecretStr("admin-password-123"),
        gemini_api_key=SecretStr("gemini-key"),
        google_credentials_file=str(cred_file),
        drive_enabled=True,
        postiz_enabled=False,
    )

    fake_brand = SimpleNamespace(
        id=uuid.uuid4(),
        slug="savanna-craft",
        name="Savanna Craft",
        drive_inbox_folder_id="1InboxId",
        drive_processed_folder_id="1ProcessedId",
        guide={
            "voice": "friendly",
            "banned_words": [],
            "hashtags": {"always": ["#SavannaCraft"], "pool": []},
            "emoji_rules": "",
            "cta_patterns": [],
            "examples": [],
        },
        is_active=True,
    )

    class _FailingDrive:
        async def list_folder_media(self, folder_id: str) -> list[DriveRemoteFile]:
            _ = folder_id
            raise DriveTransientError(
                "Transient Google Drive transport error during list_folder_media: "
                "[Errno 111] Connection refused"
            )

    failing_drive = _FailingDrive()
    dummy_ai = _DummyAI()

    async def _fake_db() -> AsyncIterator[AsyncSession]:
        session = AsyncMock(spec=AsyncSession)
        scalars_mock = MagicMock()
        scalars_mock.all.return_value = [fake_brand]
        exec_result = MagicMock()
        exec_result.scalars.return_value = scalars_mock
        exec_result.scalar_one_or_none.return_value = fake_brand
        session.execute = AsyncMock(return_value=exec_result)
        yield session

    app = create_app(
        cfg,
        drive_client=failing_drive,  # type: ignore[arg-type]
        media_analyzer=dummy_ai,
        caption_writer=dummy_ai,
    )
    app.dependency_overrides[get_settings] = lambda: cfg
    app.dependency_overrides[get_db_session] = _fake_db
    app.state.drive_client = failing_drive
    app.state.media_analyzer = dummy_ai
    app.state.caption_writer = dummy_ai

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        status_resp = await client.get("/api/v1/drive/status")
        assert status_resp.status_code == 200
        status_body = status_resp.json()
        brand = status_body["brands"][0]
        assert brand["inbox_reachable"] is False
        assert brand["processed_reachable"] is False
        assert "Inbox folder check failed" in brand["error"]
        assert "Connection refused" in brand["error"]


def test_extract_drive_folder_id_handles_urls_and_raw_ids() -> None:
    assert (
        extract_drive_folder_id(
            "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQr?usp=drive_link"
        )
        == "1AbCdEfGhIjKlMnOpQr"
    )
    assert (
        extract_drive_folder_id("https://drive.google.com/drive/u/0/folders/1XyZ_987-abc")
        == "1XyZ_987-abc"
    )
    assert (
        extract_drive_folder_id("https://drive.google.com/open?id=1OpenFolderId") == "1OpenFolderId"
    )
    assert extract_drive_folder_id("  1RawFolderId  ") == "1RawFolderId"
    assert is_placeholder_folder_id("replace-with-drive-inbox-folder-id") is True
    assert is_placeholder_folder_id("1AbCdEfGhIjKlMnOpQr") is False


def test_inspect_drive_credentials_file_missing_and_valid(tmp_path: Path) -> None:
    missing = inspect_drive_credentials_file(str(tmp_path / "missing.json"))
    assert missing.found is False
    assert missing.service_account_email is None

    cred_file = tmp_path / "google.json"
    cred_file.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "demo-project-123",
                "client_email": "sidecar-bot@demo-project-123.iam.gserviceaccount.com",
            }
        ),
        encoding="utf-8",
    )
    valid = inspect_drive_credentials_file(str(cred_file))
    assert valid.found is True
    assert valid.service_account_email == "sidecar-bot@demo-project-123.iam.gserviceaccount.com"
    assert valid.project_id == "demo-project-123"
    assert valid.error is None


async def test_drive_status_and_configure_folders_routes(tmp_path: Path) -> None:
    cred_file = tmp_path / "google.json"
    cred_file.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "social-proj",
                "client_email": "drive-sa@social-proj.iam.gserviceaccount.com",
            }
        ),
        encoding="utf-8",
    )
    cfg = Settings(
        app_env="dev",
        log_level="WARNING",
        database_url="postgresql+psycopg://app:pw@localhost:5432/sidecar",
        jwt_secret=SecretStr("drive-test-jwt-secret-key-at-least-32chars"),
        admin_email="admin@example.com",
        admin_password=SecretStr("admin-password-123"),
        gemini_api_key=SecretStr("gemini-key"),
        google_credentials_file=str(cred_file),
        drive_enabled=True,
        postiz_enabled=False,
    )

    fake_brand = SimpleNamespace(
        id=uuid.uuid4(),
        slug="savanna-craft",
        name="Savanna Craft",
        drive_inbox_folder_id="1InboxId",
        drive_processed_folder_id="1ProcessedId",
        guide={
            "voice": "friendly",
            "banned_words": [],
            "hashtags": {"always": ["#SavannaCraft"], "pool": []},
            "emoji_rules": "",
            "cta_patterns": [],
            "examples": [],
        },
        is_active=True,
    )

    fake_drive = _StubDriveGateway(
        {
            "1InboxId": [
                DriveRemoteFile(
                    id="file-1",
                    name="photo.jpg",
                    mime_type="image/jpeg",
                    size_bytes=1024,
                )
            ],
            "1ProcessedId": [],
        }
    )
    dummy_ai = _DummyAI()

    async def _fake_db() -> AsyncIterator[AsyncSession]:
        session = AsyncMock(spec=AsyncSession)
        scalars_mock = MagicMock()
        scalars_mock.all.return_value = [fake_brand]
        exec_result = MagicMock()
        exec_result.scalars.return_value = scalars_mock
        exec_result.scalar_one_or_none.return_value = fake_brand
        session.execute = AsyncMock(return_value=exec_result)
        yield session

    app = create_app(
        cfg,
        drive_client=fake_drive,
        media_analyzer=dummy_ai,
        caption_writer=dummy_ai,
    )
    app.dependency_overrides[get_settings] = lambda: cfg
    app.dependency_overrides[get_db_session] = _fake_db
    app.state.drive_client = fake_drive
    app.state.media_analyzer = dummy_ai
    app.state.caption_writer = dummy_ai

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        status_resp = await client.get("/api/v1/drive/status")
        assert status_resp.status_code == 200
        status_body = status_resp.json()
        assert status_body["drive_enabled"] is True
        assert status_body["credentials_found"] is True
        assert (
            status_body["service_account_email"] == "drive-sa@social-proj.iam.gserviceaccount.com"
        )
        assert status_body["brands"][0]["inbox_reachable"] is True
        assert status_body["brands"][0]["inbox_media_count"] == 1

        put_resp = await client.put(
            "/api/v1/drive/folders",
            data={
                "inbox_folder": "https://drive.google.com/drive/folders/1NewInbox?usp=sharing",
                "processed_folder": "https://drive.google.com/drive/folders/1NewProcessed",
                "brand_slug": "savanna-craft",
            },
        )
        assert put_resp.status_code == 200
        put_body = put_resp.json()
        assert put_body["inbox_folder_id"] == "1NewInbox"
        assert put_body["processed_folder_id"] == "1NewProcessed"
