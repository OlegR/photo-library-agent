"""Guarded ffmpeg/ffprobe video keyframe extraction adapter (ADR-005, CR-002 / Stage 1)."""

from __future__ import annotations

import math
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from photo_library_agent.errors import ExternalToolError, VolumeIOError
from photo_library_agent.tools._proc import (
    VOLUME_IO_ERRNOS,
    BoundedSubprocessOutputLimitError,
    BoundedSubprocessTimeoutError,
    run_bounded_subprocess,
)

DEFAULT_KEYFRAME_RATIOS: tuple[float, ...] = (0.10, 0.50, 0.80)
MAX_KEYFRAME_EDGE_PX = 768
MAX_KEYFRAME_BYTES = 16 * 1024 * 1024
MAX_PROBE_STDOUT_BYTES = 64 * 1024


class VideoAdapterError(ExternalToolError):
    """Raised when ffprobe/ffmpeg invocation fails or produces invalid keyframe output."""

    def __init__(self, message: str, *, is_timeout: bool = False) -> None:
        super().__init__(message)
        self.is_timeout = is_timeout


@dataclass(frozen=True, slots=True)
class VideoKeyframe:
    """Scaled JPEG keyframe extracted in-memory from a video file."""

    timestamp_sec: float
    jpeg_bytes: bytes


def _has_control_chars(value: str) -> bool:
    return "\n" in value or "\r" in value or "\0" in value


def _canonicalize_regular_video_path(path: Path) -> str:
    """Reject symlinks/non-regular files/control chars and return absolute POSIX path."""
    raw = os.fspath(path)
    if _has_control_chars(raw):
        raise VideoAdapterError(f"Control characters rejected in video path: {raw!r}")
    try:
        if path.parent.is_symlink():
            raise VideoAdapterError(f"Refusing symlink parent directory for video path: {path}")
        lst = path.lstat()
    except VideoAdapterError:
        raise
    except OSError as exc:
        if exc.errno in VOLUME_IO_ERRNOS:
            raise VolumeIOError(f"Volume I/O error stating video {path}: {exc}") from exc
        raise VideoAdapterError(f"Unreadable video path {path}: {exc}") from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise VideoAdapterError(f"Refusing symlink or non-regular video path: {path}")

    abs_path = os.path.abspath(raw)
    if _has_control_chars(abs_path) or not abs_path.startswith("/"):
        raise VideoAdapterError(f"Invalid canonical video path: {abs_path!r}")
    return abs_path


class VideoAdapter:
    """Safe wrapper around ffprobe/ffmpeg writing scaled JPEG keyframes purely to memory."""

    def __init__(
        self,
        *,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        probe_timeout_sec: float = 10.0,
        extract_timeout_sec: float = 15.0,
        max_edge_px: int = MAX_KEYFRAME_EDGE_PX,
        max_output_bytes: int = MAX_KEYFRAME_BYTES,
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin
        self.probe_timeout_sec = probe_timeout_sec
        self.extract_timeout_sec = extract_timeout_sec
        self.max_edge_px = max_edge_px
        self.max_output_bytes = max_output_bytes

    def probe_duration_sec(self, video_path: Path) -> float | None:
        """Probe video duration in seconds via ffprobe with '--' argument & file whitelist."""
        abs_path = _canonicalize_regular_video_path(video_path)
        cmd = [
            self.ffprobe_bin,
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            "--",
            abs_path,
        ]
        try:
            proc = run_bounded_subprocess(
                cmd,
                timeout_sec=self.probe_timeout_sec,
                max_stdout_bytes=MAX_PROBE_STDOUT_BYTES,
            )
        except VolumeIOError:
            raise
        except BoundedSubprocessTimeoutError as exc:
            raise VideoAdapterError(f"ffprobe timed out for {video_path}", is_timeout=True) from exc
        except BoundedSubprocessOutputLimitError as exc:
            raise VideoAdapterError(f"ffprobe output overflow for {video_path}: {exc}") from exc
        except OSError as exc:
            raise VideoAdapterError(f"Failed executing {self.ffprobe_bin}: {exc}") from exc

        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise VideoAdapterError(
                f"ffprobe failed (rc={proc.returncode}) for {video_path}: {err or 'unknown error'}"
            )

        raw_out = proc.stdout.decode("utf-8", errors="replace").strip()
        if not raw_out or raw_out.upper() == "N/A":
            return None
        first_line = raw_out.splitlines()[0].strip()
        try:
            duration = float(first_line)
        except ValueError:
            return None
        if not math.isfinite(duration) or duration <= 0.0:
            return None
        return duration

    def _extract_frame_at(self, abs_path: str, timestamp_sec: float) -> bytes | None:
        edge = max(64, int(self.max_edge_px))
        scale_filter = f"scale='if(gte(iw,ih),min({edge},iw),-2)':'if(gt(ih,iw),min({edge},ih),-2)'"
        cmd = [
            self.ffmpeg_bin,
            "-nostdin",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-ss",
            f"{max(0.0, timestamp_sec):.3f}",
            "-i",
            abs_path,
            "-frames:v",
            "1",
            "-vf",
            scale_filter,
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
        ]
        try:
            proc = run_bounded_subprocess(
                cmd,
                timeout_sec=self.extract_timeout_sec,
                max_stdout_bytes=self.max_output_bytes,
            )
        except VolumeIOError:
            raise
        except BoundedSubprocessTimeoutError as exc:
            raise VideoAdapterError(
                f"ffmpeg timed out at t={timestamp_sec:.2f}s for {abs_path}",
                is_timeout=True,
            ) from exc
        except BoundedSubprocessOutputLimitError as exc:
            raise VideoAdapterError(
                f"ffmpeg keyframe exceeded limit for {abs_path}: {exc}"
            ) from exc
        except OSError as exc:
            raise VideoAdapterError(f"Failed executing {self.ffmpeg_bin}: {exc}") from exc

        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise VideoAdapterError(
                f"ffmpeg failed (rc={proc.returncode}) for {abs_path}: {err or 'unknown error'}"
            )
        if not proc.stdout.startswith(b"\xff\xd8\xff"):
            return None
        return proc.stdout

    def extract_keyframes(self, video_path: Path, *, max_frames: int = 3) -> list[VideoKeyframe]:
        """Extract 1..3 representative scaled JPEG keyframes cleanly via ffmpeg pipe."""
        if max_frames < 1 or max_frames > 3:
            raise ValueError(f"max_frames must be between 1 and 3; got {max_frames}")
        abs_path = _canonicalize_regular_video_path(video_path)
        duration = self.probe_duration_sec(video_path)

        ratios_by_count: dict[int, tuple[float, ...]] = {
            1: (0.25,),
            2: (0.20, 0.65),
            3: DEFAULT_KEYFRAME_RATIOS,
        }
        if duration is not None and duration > 0.25:
            targets = [
                round(min(duration * r, max(0.0, duration - 0.05)), 3)
                for r in ratios_by_count[max_frames]
            ]
        else:
            targets = [0.0]

        frames: list[VideoKeyframe] = []
        last_error: VideoAdapterError | None = None
        for ts in targets:
            try:
                jpeg_bytes = self._extract_frame_at(abs_path, ts)
            except VideoAdapterError as exc:
                if exc.is_timeout:
                    raise
                last_error = exc
                continue
            if jpeg_bytes is not None:
                frames.append(VideoKeyframe(timestamp_sec=ts, jpeg_bytes=jpeg_bytes))

        if not frames and targets != [0.0]:
            try:
                fallback = self._extract_frame_at(abs_path, 0.0)
            except VideoAdapterError as exc:
                if exc.is_timeout:
                    raise
                last_error = exc
            else:
                if fallback is not None:
                    frames.append(VideoKeyframe(timestamp_sec=0.0, jpeg_bytes=fallback))

        if not frames:
            if last_error is not None:
                raise last_error
            raise VideoAdapterError(f"No readable video keyframes extracted from {video_path}")
        return frames
