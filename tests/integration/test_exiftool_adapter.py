"""Integration tests for ExifToolBatchAdapter (-stay_open True, safety, classifier)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from photo_library_agent.tools.exiftool_adapter import (
    ExifToolBatchAdapter,
    ExifToolCorruptedFileError,
    ExifToolSystemIOError,
    ExifToolUnsupportedTagError,
    classify_exiftool_error,
)
from tests.fixtures.synthetic import write_synthetic_jpeg, write_synthetic_xmp

pytestmark = pytest.mark.integration


def test_single_persistent_process_handles_reads_writes_and_arg_injection(
    tmp_path: Path,
) -> None:
    assert shutil.which("exiftool") is not None, "exiftool must be installed for integration tests"

    normal = write_synthetic_jpeg(tmp_path / "normal.jpg")
    dash_name = write_synthetic_jpeg(tmp_path / "-leading_dash.jpg")
    at_name = write_synthetic_jpeg(tmp_path / "@leading_at.jpg")
    newline_name = write_synthetic_jpeg(tmp_path / "line\nbreak.jpg")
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
            [normal, dash_name, at_name, newline_name, corrupt_file, bin_corrupt]
        )
        assert et.pid == initial_pid
        assert normal in tags_map
        assert dash_name in tags_map
        assert at_name in tags_map
        assert newline_name in tags_map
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
