from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from anthropic.types import TextBlock, Usage
from googleapiclient.errors import HttpError

from app.assets.intent import AssetIntent
from app.brands.schemas import BrandGuide
from app.integrations.claude import (
    ClaudeClient,
    ClaudePermanentError,
    GeneratedCaptionsPayload,
)
from app.integrations.drive import (
    DrivePermanentError,
    DriveTransientError,
    GoogleDriveClient,
)
from app.integrations.media import FfmpegFrameExtractor, MediaProcessingError


async def test_claude_client_analyze_and_generate_captions(tmp_path: Path) -> None:
    img = tmp_path / "sample.jpg"
    await asyncio.to_thread(img.write_bytes, b"\xff\xd8\xff\xe0jpeg")

    fake_async_anthropic = MagicMock()
    fake_async_anthropic.close = AsyncMock()
    fake_async_anthropic.messages = MagicMock()
    fake_async_anthropic.messages.create = AsyncMock(
        return_value=SimpleNamespace(
            content=[TextBlock(type="text", text="Bright leather sandals on white sand.")],
            usage=Usage(
                input_tokens=200,
                output_tokens=40,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
            ),
        )
    )
    parsed_payload = GeneratedCaptionsPayload(
        caption_facebook="Step into coastal comfort #LamuWalk",
        caption_instagram="Coastal comfort ✨ #LamuWalk #Kenya",
        caption_bluesky="Handcrafted for Nairobi #SavannaCraft",
    )
    fake_async_anthropic.messages.parse = AsyncMock(
        return_value=SimpleNamespace(
            parsed_output=parsed_payload,
            usage=Usage(
                input_tokens=250,
                output_tokens=70,
                cache_creation_input_tokens=150,
                cache_read_input_tokens=0,
            ),
        )
    )

    client = ClaudeClient(
        api_key="sk-ant-test",
        model="claude-sonnet-5-5",
        client=fake_async_anthropic,
    )
    analysis = await client.analyze_media([img], mime_type="image/jpeg")
    assert "leather sandals" in analysis.summary
    assert analysis.usage.input_tokens == 200

    guide = BrandGuide(
        voice="sunny coastal Kenyan",
        banned_words=["cheap"],
        hashtags={"always": ["#LamuWalk"], "pool": ["#Kenya"]},
    )
    gen = await client.generate_captions(
        analysis=analysis.summary,
        guide=guide,
        intent=AssetIntent(campaign="summer", cta="Shop now", target_date="2027-01-10"),
        violation_feedback=["facebook: missing #LamuWalk"],
    )
    assert gen.captions.caption_facebook.endswith("#LamuWalk")
    assert gen.usage.cache_creation_input_tokens == 150

    with pytest.raises(ClaudePermanentError):
        await client.analyze_media([])


async def test_google_drive_client_list_download_move_and_error_mapping(
    tmp_path: Path,
) -> None:
    cred_file = tmp_path / "sa.json"
    await asyncio.to_thread(cred_file.write_text, '{"type":"service_account"}')

    drive = GoogleDriveClient(credentials_file=str(cred_file), max_media_bytes=1024)

    fake_service = MagicMock()
    # 1) list_folder_media filters unsupported mimes & oversize files
    fake_service.files.return_value.list.return_value.execute.return_value = {
        "files": [
            {"id": "f-ok", "name": "pic.jpg", "mimeType": "image/jpeg", "size": "512"},
            {"id": "f-big", "name": "huge.mp4", "mimeType": "video/mp4", "size": "99999"},
            {"id": "f-pdf", "name": "doc.pdf", "mimeType": "application/pdf", "size": "100"},
        ]
    }
    # 2) move_file idempotent when already in processed folder, then normal move
    fake_service.files.return_value.get.return_value.execute.side_effect = [
        {"parents": ["proc-folder"]},
        {"parents": ["inbox-folder"]},
    ]
    fake_service.files.return_value.update.return_value.execute.return_value = {
        "id": "f-ok",
        "parents": ["proc-folder"],
    }

    with patch.object(drive, "_build_service", return_value=fake_service):
        listed = await drive.list_folder_media("inbox-folder")
        assert len(listed) == 1
        assert listed[0].id == "f-ok"

        # Already moved -> update not called
        await drive.move_file(
            "f-ok",
            from_folder_id="inbox-folder",
            to_folder_id="proc-folder",
        )
        assert fake_service.files.return_value.update.call_count == 0

        # In inbox -> update called with addParents & removeParents
        await drive.move_file(
            "f-ok",
            from_folder_id="inbox-folder",
            to_folder_id="proc-folder",
        )
        assert fake_service.files.return_value.update.call_count == 1

        # Download streaming + oversize protection
        dest = tmp_path / "dl.jpg"

        class _FakeDownloader:
            def __init__(self, fh: object, _req: object, chunksize: int) -> None:
                _ = chunksize
                self._fh = fh

            def next_chunk(self) -> tuple[None, bool]:
                self._fh.write(b"x" * 256)  # type: ignore[attr-defined]
                self._fh.flush()  # type: ignore[attr-defined]
                return None, True

        with patch("app.integrations.drive.MediaIoBaseDownload", _FakeDownloader):
            written = await drive.download_to_path("f-ok", dest)
            assert written == 256

    # Missing credentials file -> DrivePermanentError
    missing_drive = GoogleDriveClient(credentials_file=str(tmp_path / "missing.json"))
    with pytest.raises(DrivePermanentError):
        await missing_drive.list_folder_media("inbox")

    # HttpError 429 -> DriveTransientError, 403 -> DrivePermanentError
    resp_429 = SimpleNamespace(status=429, reason="Too Many Requests")
    resp_403 = SimpleNamespace(status=403, reason="Forbidden")
    from app.integrations.drive import _map_http_error

    assert isinstance(_map_http_error(HttpError(resp_429, b"rate"), "list"), DriveTransientError)
    assert isinstance(_map_http_error(HttpError(resp_403, b"denied"), "list"), DrivePermanentError)
    _ = httpx


async def test_ffmpeg_fallback_when_duration_unprobeable_and_zero_frames(
    tmp_path: Path,
) -> None:
    vid = tmp_path / "short.mp4"
    await asyncio.to_thread(vid.write_bytes, b"mp4")
    extractor = FfmpegFrameExtractor()

    # Fallback path when ffprobe returns non-zero: runs fps=1 fallback
    async def _fallback_exec(*args: str) -> tuple[int, str, str]:
        if args[0] == "ffprobe":
            return 1, "", "no duration"
        out_frame = tmp_path / "frames" / "frame_01.jpg"
        await asyncio.to_thread(out_frame.write_bytes, b"\xff\xd8\xff\xe0jpg")
        return 0, "", ""

    with patch.object(extractor, "_run_exec", side_effect=_fallback_exec):
        frames = await extractor.extract_frames(vid, tmp_path / "frames", num_frames=4)
        assert len(frames) == 1

    # Corrupt video producing zero frames raises MediaProcessingError
    async def _empty_exec(*_args: str) -> tuple[int, str, str]:
        return 1, "", "Invalid data found when processing input"

    with (
        patch.object(extractor, "_run_exec", side_effect=_empty_exec),
        pytest.raises(MediaProcessingError, match="zero frames"),
    ):
        await extractor.extract_frames(vid, tmp_path / "empty_frames", num_frames=4)
