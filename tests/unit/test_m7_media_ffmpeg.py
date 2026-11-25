from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import pytest

from app.integrations.media import (
    FfmpegFrameExtractor,
    MediaProcessingError,
    compute_sample_timestamps,
)


def test_compute_sample_timestamps_clamps_4_to_6_frames() -> None:
    ts = compute_sample_timestamps(10.0, 5)
    assert len(ts) == 5
    assert ts[0] == 1.0
    assert ts[-1] == 9.0

    # Clamps <4 up to 4 and >6 down to 6
    assert len(compute_sample_timestamps(20.0, 2)) == 4
    assert len(compute_sample_timestamps(20.0, 10)) == 6
    assert compute_sample_timestamps(0.2, 5) == [0.0]


async def test_ffmpeg_extractor_invokes_exec_and_writes_frames(tmp_path: Path) -> None:
    video_file = tmp_path / "clip.mp4"
    await asyncio.to_thread(video_file.write_bytes, b"\x00\x00\x00\x18ftypmp42fakevideo")
    out_dir = tmp_path / "frames"

    extractor = FfmpegFrameExtractor(ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    calls: list[tuple[str, ...]] = []

    async def _fake_run_exec(*args: str) -> tuple[int, str, str]:
        calls.append(args)
        if args[0] == "ffprobe":
            return 0, "12.500", ""
        # Write fake JPEG output to final positional arg
        target_path = Path(args[-1])
        await asyncio.to_thread(target_path.write_bytes, b"\xff\xd8\xff\xe0frame")
        return 0, "", ""

    with patch.object(extractor, "_run_exec", side_effect=_fake_run_exec):
        frames = await extractor.extract_frames(video_file, out_dir, num_frames=5)

    assert len(frames) == 5
    assert calls[0][0] == "ffprobe"
    assert sum(1 for c in calls if c[0] == "ffmpeg") == 5


async def test_ffmpeg_extractor_raises_when_binary_missing(tmp_path: Path) -> None:
    extractor = FfmpegFrameExtractor(
        ffmpeg_bin="nonexistent_ffmpeg_bin_xyz",
        ffprobe_bin="nonexistent_ffprobe_bin_xyz",
    )
    video_file = tmp_path / "clip.mp4"
    await asyncio.to_thread(video_file.write_bytes, b"data")

    with pytest.raises(MediaProcessingError, match="not installed"):
        await extractor.extract_frames(video_file, tmp_path / "out")
