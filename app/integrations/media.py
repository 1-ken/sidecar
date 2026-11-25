from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Protocol


class MediaProcessingError(Exception):
    """Raised when ffprobe / ffmpeg fails to inspect or extract video frames."""


class VideoFrameExtractor(Protocol):
    async def extract_frames(
        self,
        video_path: Path,
        output_dir: Path,
        *,
        num_frames: int = 5,
    ) -> list[Path]: ...


def compute_sample_timestamps(duration_seconds: float, num_frames: int) -> list[float]:
    """Compute 4-6 evenly spaced timestamps within [10%, 90%] of video duration."""
    clamped_count = max(4, min(6, num_frames))
    if duration_seconds <= 0.5:
        return [0.0]
    start = duration_seconds * 0.10
    end = duration_seconds * 0.90
    if clamped_count == 1 or end <= start:
        return [round(duration_seconds * 0.5, 3)]
    step = (end - start) / (clamped_count - 1)
    return [round(start + i * step, 3) for i in range(clamped_count)]


def _list_non_empty_jpegs(directory: Path) -> list[Path]:
    frames = sorted(directory.glob("frame_*.jpg"))
    return [f for f in frames if f.is_file() and f.stat().st_size > 0]


class FfmpegFrameExtractor:
    """
    Async video keyframe extractor using asyncio.create_subprocess_exec
    (never shell=True per Spec §3 & §11).
    """

    def __init__(
        self,
        *,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        timeout_seconds: float = 45.0,
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self.timeout_seconds = timeout_seconds

    async def _run_exec(self, *args: str) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise MediaProcessingError(
                f"Required media binary '{args[0]}' is not installed on PATH"
            ) from exc

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.timeout_seconds,
            )
        except TimeoutError as exc:
            proc.kill()
            await proc.communicate()
            raise MediaProcessingError(
                f"Media command '{args[0]}' timed out after {self.timeout_seconds}s"
            ) from exc

        code = proc.returncode if proc.returncode is not None else 1
        return (
            code,
            stdout_b.decode("utf-8", errors="replace").strip(),
            stderr_b.decode("utf-8", errors="replace").strip(),
        )

    async def probe_duration_seconds(self, video_path: Path) -> float | None:
        code, stdout, _stderr = await self._run_exec(
            self.ffprobe_bin,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        )
        if code != 0 or not stdout:
            return None
        try:
            val = float(stdout.splitlines()[0].strip())
            return val if val > 0 else None
        except ValueError:
            return None

    async def extract_frames(
        self,
        video_path: Path,
        output_dir: Path,
        *,
        num_frames: int = 5,
    ) -> list[Path]:
        """Extract 4-6 evenly spaced JPEG frames scaled to max 1280px width."""
        clamped_count = max(4, min(6, num_frames))
        await asyncio.to_thread(output_dir.mkdir, parents=True, exist_ok=True)

        duration = await self.probe_duration_seconds(video_path)
        last_err = ""

        if duration is not None and duration >= 1.0:
            timestamps = compute_sample_timestamps(duration, clamped_count)
            for idx, ts in enumerate(timestamps, start=1):
                out_file = output_dir / f"frame_{idx:02d}.jpg"
                code, _out, err = await self._run_exec(
                    self.ffmpeg_bin,
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    f"{ts:.3f}",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale='min(1280,iw)':-2",
                    "-q:v",
                    "3",
                    str(out_file),
                )
                if code != 0:
                    last_err = err

        extracted = await asyncio.to_thread(_list_non_empty_jpegs, output_dir)
        if not extracted:
            # Fallback for very short clips or containers without seekable duration metadata
            pattern = str(output_dir / "frame_%02d.jpg")
            code, _out, err = await self._run_exec(
                self.ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(video_path),
                "-vf",
                "fps=1,scale='min(1280,iw)':-2",
                "-frames:v",
                str(clamped_count),
                "-q:v",
                "3",
                pattern,
            )
            if code != 0:
                last_err = err
            extracted = await asyncio.to_thread(_list_non_empty_jpegs, output_dir)

        if not extracted:
            detail = f": {last_err[:300]}" if last_err else ""
            raise MediaProcessingError(
                f"ffmpeg extracted zero frames from video '{video_path.name}'{detail}"
            )
        return extracted
