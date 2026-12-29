"""Integration tests for ExifToolBatchAdapter (-stay_open True, safety, classifier)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from photo_library_agent.tools.exiftool_adapter import (
    ExifToolBatchAdapter,
    ExifToolCorruptedFileError,
    ExifToolSystemIOError,
    ExifToolUnsupportedTagError,
    classify_exiftool_error,
)
from tests.fixtures.synthetic import write_synthetic_dng, write_synthetic_jpeg, write_synthetic_xmp

pytestmark = pytest.mark.integration


def test_single_persistent_process_handles_reads_writes_and_arg_injection(
    tmp_path: Path,
) -> None:
    assert shutil.which("exiftool") is not None, "exiftool must be installed for integration tests"

    normal = write_synthetic_jpeg(tmp_path / "normal.jpg")
    dash_name = write_synthetic_jpeg(tmp_path / "-leading_dash.jpg")
    at_name = write_synthetic_jpeg(tmp_path / "@leading_at.jpg")
    newline_name = write_synthetic_jpeg(tmp_path / "line\nbreak.jpg")
    spoof_name = write_synthetic_jpeg(tmp_path / "{ready1}.jpg")
    corrupt_file = tmp_path / "corrupt.jpg"
    corrupt_file.write_bytes(b"\xff\xd8\xff\x00not-a-valid-jpeg")
    bin_corrupt = tmp_path / "bin_corrupt.jpg"
    bin_corrupt.write_bytes(b"\x00\x01\x02\x03\x04\x05\x06\x07")
    xmp_file = write_synthetic_xmp(tmp_path / "sample.xmp")

    with ExifToolBatchAdapter(chunk_size=2) as et:
        et.start()
        initial_pid = et.pid
        assert initial_pid is not None

        tags_map, err_map = et.read_tags_batch(
            [normal, dash_name, at_name, newline_name, spoof_name, corrupt_file, bin_corrupt]
        )
        assert et.pid == initial_pid
        assert normal in tags_map
        assert dash_name in tags_map
        assert at_name in tags_map
        assert newline_name in tags_map
        assert spoof_name in tags_map
        assert tags_map[normal]["File:FileTypeExtension"] in {"JPG", "JPEG"}
        assert corrupt_file in err_map
        assert bin_corrupt in err_map
        assert isinstance(err_map[corrupt_file], ExifToolCorruptedFileError)
        assert isinstance(err_map[bin_corrupt], ExifToolCorruptedFileError)

        # Write tags on staged copy & XMP using the SAME persistent process
        et.write_tags_staged(
            normal,
            {
                "EXIF:DateTimeOriginal": "2026:12:01 19:02:11",
                "XMP:DateCreated": "2026:12:01 19:02:11+02:00",
            },
        )
        et.write_tags_staged(
            xmp_file, {"XMP:DateCreated": "2026:12:01 19:05:00+02:00"}, is_xmp=True
        )
        assert et.pid == initial_pid

        re_read = et.read_tags(normal)
        assert re_read["ExifIFD:DateTimeOriginal"] == "2026:12:01 19:02:11"
        xmp_read = et.read_tags(xmp_file)
        assert str(xmp_read["XMP-photoshop:DateCreated"]).startswith("2026:12:01 19:05:00")

        # Reject invalid tag keys & control characters in values
        with pytest.raises(ValueError, match="Invalid ExifTool tag key"):
            et.write_tags_staged(normal, {"Artist<": "/etc/passwd"})
        with pytest.raises(ValueError, match="Control character"):
            et.write_tags_staged(normal, {"XMP:DateCreated": "2026:12:01\n-stay_open=False"})


def test_chunk_timeout_restarts_and_falls_back_without_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p1 = write_synthetic_jpeg(tmp_path / "p1.jpg")
    p2 = write_synthetic_jpeg(tmp_path / "p2.jpg")

    with ExifToolBatchAdapter(chunk_size=2, chunk_timeout_sec=2.0) as et:
        et.start()
        first_pid = et.pid
        assert first_pid is not None
        orig_exec = et._execute_stay_open
        calls = {"n": 0}

        def timeout_first_chunk(args: list[str], timeout: float) -> tuple[str, str]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("simulated chunk hang")
            return orig_exec(args, timeout)

        monkeypatch.setattr(et, "_execute_stay_open", timeout_first_chunk)
        tags_map, err_map = et.read_tags_batch([p1, p2])
        assert p1 in tags_map and p2 in tags_map and err_map == {}
        assert et.pid is not None and et.pid != first_pid


def test_write_zero_files_updated_and_raw_preview_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jpg = write_synthetic_jpeg(tmp_path / "w.jpg")
    with ExifToolBatchAdapter() as et:
        monkeypatch.setattr(
            et, "_execute_stay_open", lambda args, timeout: ("    0 image files updated\n", "")
        )
        with pytest.raises(ExifToolCorruptedFileError, match="0 files"):
            et.write_tags_staged(jpg, {"EXIF:DateTimeOriginal": "2026:12:01 10:00:00"})

        # Preview absent returns None; subprocess timeout translates cleanly
        assert et.extract_raw_preview(jpg) is None

        real_wait = subprocess.Popen.wait

        def raise_timeout(self: subprocess.Popen[bytes], *args: object, **kwargs: object) -> int:
            if "-b" in getattr(self, "args", ()):
                raise subprocess.TimeoutExpired(cmd=["exiftool"], timeout=1.0)
            return int(real_wait(self, *args, **kwargs))  # type: ignore[arg-type]

        monkeypatch.setattr(subprocess.Popen, "wait", raise_timeout)
        with pytest.raises(ExifToolCorruptedFileError, match="timed out"):
            et.extract_raw_preview(jpg)


def test_error_classifier_categories() -> None:
    assert isinstance(
        classify_exiftool_error("Error: No space left on device", 1),
        ExifToolSystemIOError,
    )
    assert isinstance(
        classify_exiftool_error("Warning: Writing of 3GP files is not yet supported", 0),
        ExifToolUnsupportedTagError,
    )
    assert isinstance(
        classify_exiftool_error("Error: File format error - test.jpg", 1),
        ExifToolCorruptedFileError,
    )


def test_extract_raw_previews_batch_persistent_and_mixed_corrupt(tmp_path: Path) -> None:
    """Verify -stay_open -q batch preview extraction & mixed-chunk single-file fallback."""
    valid_a = write_synthetic_dng(
        tmp_path / "valid_a.dng", preview_size=(120, 90), preview_color=(40, 120, 180)
    )
    newline_b = write_synthetic_dng(
        tmp_path / "line\nbreak_b.dng", preview_size=(120, 90), preview_color=(180, 60, 40)
    )
    no_prev = write_synthetic_dng(tmp_path / "no_prev.dng")
    corrupt_c = tmp_path / "corrupt_c.dng"
    # Malformed TIFF IFD0 entry count (0xFFFF) triggers ExifTool 'Bad IFD0 directory' error
    corrupt_c.write_bytes(b"II*\x00\x08\x00\x00\x00\xff\xff" + b"\x00" * 16)

    with ExifToolBatchAdapter(chunk_size=16) as et:
        et.start()
        pid_before = et.pid
        assert pid_before is not None

        # First batch of clean DNGs uses persistent -stay_open with zero fallback spawns
        previews, errs = et.extract_raw_previews_batch([valid_a, newline_b, no_prev], batch_size=2)
        assert et.pid == pid_before
        assert errs == {}
        p_valid = previews[valid_a]
        p_nl = previews[newline_b]
        assert p_valid is not None and p_valid.startswith(b"\xff\xd8")
        assert p_nl is not None and p_nl.startswith(b"\xff\xd8")
        assert previews[no_prev] is None

        # Mixed chunk with corrupt first triggers fallback while preserving healthy DNG bytes
        previews2, errs2 = et.extract_raw_previews_batch(
            [corrupt_c, valid_a, no_prev], batch_size=4
        )
        p_valid2 = previews2[valid_a]
        assert p_valid2 is not None and p_valid2.startswith(b"\xff\xd8")
        assert previews2[no_prev] is None
        assert corrupt_c in errs2 and isinstance(errs2[corrupt_c], ExifToolCorruptedFileError)


def test_extract_raw_previews_batch_timeout_restart_volume_io_and_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify timeout restart, JpgFromRaw fallback, empty/bad base64, symlink & SystemIO abort."""
    import base64

    valid_a = write_synthetic_dng(
        tmp_path / "a.dng", preview_size=(120, 90), preview_color=(20, 100, 180)
    )
    jpg_from_raw_only = tmp_path / "jfr.dng"
    jpg_from_raw_only.write_bytes(b"stub")
    symlink_raw = tmp_path / "sym.dng"
    symlink_raw.symlink_to(valid_a)

    # 1. Timeout on batch chunk triggers _restart() and _fallback_single_raw_previews cleanly
    with ExifToolBatchAdapter(chunk_size=4, chunk_timeout_sec=2.0) as et:
        et.start()
        pid0 = et.pid
        assert pid0 is not None
        orig_exec = et._execute_stay_open
        calls = {"n": 0}

        def _timeout_once(args: list[str], timeout: float) -> tuple[str, str]:
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("simulated batch raw hang")
            return orig_exec(args, timeout)

        monkeypatch.setattr(et, "_execute_stay_open", _timeout_once)
        previews, errs = et.extract_raw_previews_batch([valid_a], batch_size=4)
        assert errs == {}
        assert previews[valid_a] is not None and previews[valid_a].startswith(b"\xff\xd8")
        assert et.pid is not None and et.pid != pid0
        monkeypatch.undo()

        # 2. Symlink is rejected per-file without aborting batch; JpgFromRaw fallback & empty base64
        jfr_b64 = "base64:" + base64.b64encode(b"\xff\xd8\xff\xe0VALID_JFR").decode("ascii")
        empty_b64_rec = tmp_path / "empty_b64.dng"
        bad_b64_rec = tmp_path / "bad_b64.dng"
        empty_b64_rec.write_bytes(b"stub")
        bad_b64_rec.write_bytes(b"stub")

        payload = [
            {"SourceFile": str(jpg_from_raw_only), "PreviewImage": "", "JpgFromRaw": jfr_b64},
            {"SourceFile": str(empty_b64_rec), "PreviewImage": "base64:"},
            {"SourceFile": str(bad_b64_rec), "PreviewImage": "base64:!!!NOT_BASE64!!!"},
        ]
        import json

        monkeypatch.setattr(
            et, "_execute_stay_open", lambda _a, timeout=30.0: (json.dumps(payload), "")
        )
        p_map, e_map = et.extract_raw_previews_batch(
            [symlink_raw, jpg_from_raw_only, empty_b64_rec, bad_b64_rec], batch_size=8
        )
        assert symlink_raw in e_map and isinstance(e_map[symlink_raw], ExifToolCorruptedFileError)
        assert p_map[jpg_from_raw_only] == b"\xff\xd8\xff\xe0VALID_JFR"
        assert p_map[empty_b64_rec] is None
        assert bad_b64_rec in e_map and isinstance(e_map[bad_b64_rec], ExifToolCorruptedFileError)
        monkeypatch.undo()

        # 3. ExifToolSystemIOError in batch stderr propagates loudly
        monkeypatch.setattr(
            et,
            "_execute_stay_open",
            lambda _a, timeout=30.0: ("", "Error: Input/output error reading file"),
        )
        with pytest.raises(ExifToolSystemIOError, match="Input/output error"):
            et.extract_raw_previews_batch([valid_a], batch_size=4)
