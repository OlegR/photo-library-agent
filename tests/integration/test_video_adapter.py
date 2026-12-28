"""Integration tests for real ffmpeg/ffprobe VideoAdapter keyframe extraction."""

from __future__ import annotations

import errno
import io
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from photo_library_agent.errors import VolumeIOError
from photo_library_agent.tools import _proc, video_adapter
from photo_library_agent.tools._proc import (
    BoundedProcessResult,
    BoundedSubprocessOutputLimitError,
    BoundedSubprocessTimeoutError,
)
from photo_library_agent.tools.video_adapter import VideoAdapter, VideoAdapterError
from tests.fixtures.synthetic import write_synthetic_mp4_with_ffmpeg


def test_video_adapter_extracts_downscaled_keyframes_landscape_and_portrait(tmp_path: Path) -> None:
    adapter = VideoAdapter()
    landscape = write_synthetic_mp4_with_ffmpeg(
        tmp_path / "landscape.mp4", width=1280, height=720, duration_sec=2.0, color="blue"
    )
    portrait = write_synthetic_mp4_with_ffmpeg(
        tmp_path / "portrait.mp4", width=720, height=1280, duration_sec=1.5, color="green"
    )
    small = write_synthetic_mp4_with_ffmpeg(
        tmp_path / "small.mp4", width=320, height=240, duration_sec=1.0, color="red"
    )

    dur = adapter.probe_duration_sec(landscape)
    assert dur is not None and 1.8 <= dur <= 2.2

    l_frames = adapter.extract_keyframes(landscape, max_frames=3)
    assert len(l_frames) == 3
    for frame in l_frames:
        assert frame.jpeg_bytes.startswith(b"\xff\xd8\xff")
        with Image.open(io.BytesIO(frame.jpeg_bytes)) as img:
            assert img.size == (768, 432)

    p_frames = adapter.extract_keyframes(portrait, max_frames=2)
    assert len(p_frames) == 2
    for frame in p_frames:
        with Image.open(io.BytesIO(frame.jpeg_bytes)) as img:
            assert max(img.size) <= 768
            assert img.size == (432, 768)

    # Small video must not be upscaled beyond source resolution.
    s_frames = adapter.extract_keyframes(small, max_frames=1)
    assert len(s_frames) == 1
    with Image.open(io.BytesIO(s_frames[0].jpeg_bytes)) as img:
        assert img.size == (320, 240)


def test_video_adapter_arg_injection_symlink_and_corrupt_guards(tmp_path: Path) -> None:
    adapter = VideoAdapter()
    dash_colon = write_synthetic_mp4_with_ffmpeg(
        tmp_path / "-weird:clip (1).mp4", width=320, height=240, duration_sec=1.0
    )
    frames = adapter.extract_keyframes(dash_colon, max_frames=1)
    assert len(frames) == 1

    symlink_vid = tmp_path / "link.mp4"
    symlink_vid.symlink_to(dash_colon)
    with pytest.raises(VideoAdapterError, match="symlink"):
        adapter.extract_keyframes(symlink_vid)

    with pytest.raises(VideoAdapterError, match="Control characters"):
        adapter.probe_duration_sec(tmp_path / "bad\nclip.mp4")

    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_bytes(b"not-a-valid-video-stream" * 10)
    with pytest.raises(VideoAdapterError):
        adapter.extract_keyframes(corrupt)


def test_video_adapter_short_clip_na_fallback_timeouts_limits_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = VideoAdapter()

    with pytest.raises(ValueError, match="max_frames"):
        adapter.extract_keyframes(tmp_path / "unused.mp4", max_frames=0)
    with pytest.raises(ValueError, match="max_frames"):
        adapter.extract_keyframes(tmp_path / "unused.mp4", max_frames=4)

    # Real 0.15s short clip (duration <= 0.25s -> single t=0.0 keyframe)
    short_clip = write_synthetic_mp4_with_ffmpeg(
        tmp_path / "short.mp4", width=160, height=120, duration_sec=0.15
    )
    short_frames = adapter.extract_keyframes(short_clip, max_frames=3)
    assert len(short_frames) == 1
    assert short_frames[0].timestamp_sec == 0.0

    # Audio-only MP4 (has duration, 0 video frames -> VideoAdapterError)
    audio_only = tmp_path / "audio_only.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t",
            "0.8",
            str(audio_only),
        ],
        check=True,
        capture_output=True,
    )
    with pytest.raises(VideoAdapterError):
        adapter.extract_keyframes(audio_only)

    # Symlink parent dir rejected cleanly
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    write_synthetic_mp4_with_ffmpeg(real_dir / "clip.mp4", width=160, height=120, duration_sec=1.0)
    sym_dir = tmp_path / "sym_dir"
    sym_dir.symlink_to(real_dir)
    with pytest.raises(VideoAdapterError, match="symlink parent"):
        adapter.extract_keyframes(sym_dir / "clip.mp4")

    # Mocked N/A duration + high-ratio seek miss falling back to t=0.0
    monkeypatch.setattr(adapter, "probe_duration_sec", lambda _p: 2.0)
    calls: list[float] = []

    def _miss_until_zero(abs_path: str, ts: float) -> bytes | None:
        calls.append(ts)
        return b"\xff\xd8\xff\xd9" if ts == 0.0 else None

    monkeypatch.setattr(adapter, "_extract_frame_at", _miss_until_zero)
    fb_frames = adapter.extract_keyframes(short_clip, max_frames=3)
    assert fb_frames[0].timestamp_sec == 0.0
    assert calls[-1] == 0.0 and len(calls) == 4
    monkeypatch.undo()

    # Fast timeout abort (must NOT retry 3 more timestamps on TimeoutExpired!)
    extract_calls = 0

    def _timeout_run(cmd: object, **kwargs: object) -> BoundedProcessResult:
        nonlocal extract_calls
        extract_calls += 1
        if "ffprobe" in str(cmd):
            return BoundedProcessResult(0, b"2.0\n", b"")
        raise BoundedSubprocessTimeoutError("timed out")

    monkeypatch.setattr(video_adapter, "run_bounded_subprocess", _timeout_run)
    with pytest.raises(VideoAdapterError, match="timed out"):
        adapter.extract_keyframes(short_clip, max_frames=3)
    assert extract_calls == 2  # 1 probe + 1 failed frame seek (no 4x retry)
    monkeypatch.undo()

    # Output byte cap overrun + N/A probe + VolumeIOError propagation
    def _na_run(cmd: object, **kwargs: object) -> BoundedProcessResult:
        return BoundedProcessResult(0, b"N/A\n", b"")

    monkeypatch.setattr(video_adapter, "run_bounded_subprocess", _na_run)
    assert adapter.probe_duration_sec(short_clip) is None

    def _limit_run(cmd: object, **kwargs: object) -> BoundedProcessResult:
        raise BoundedSubprocessOutputLimitError("stdout", 128)

    monkeypatch.setattr(video_adapter, "run_bounded_subprocess", _limit_run)
    with pytest.raises(VideoAdapterError, match=r"exceeded limit|overflow"):
        adapter.probe_duration_sec(short_clip)

    def _eacces_popen(*args: object, **kwargs: object) -> object:
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.undo()
    monkeypatch.setattr(_proc.subprocess, "Popen", _eacces_popen)
    with pytest.raises(VolumeIOError):
        adapter.probe_duration_sec(short_clip)
