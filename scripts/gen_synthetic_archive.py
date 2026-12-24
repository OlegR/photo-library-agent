#!/usr/bin/env python3
"""Generate NFR-1 synthetic archive tree (default 100k files per EVALS.md §3)."""

from __future__ import annotations

import argparse
import io
import struct
from datetime import UTC, datetime
from pathlib import Path

from PIL import Image

from photo_library_agent.pipeline.naming import UKRAINIAN_MONTHS

_MAC_EPOCH_UTC = datetime(1904, 1, 1, 0, 0, 0, tzinfo=UTC)


def _jpeg_template_bytes() -> bytes:
    """Build minimal valid JPEG with real APP1 EXIF DateTimeOriginal in pure Python."""
    buf = io.BytesIO()
    img = Image.new("RGB", (8, 8), (45, 90, 135))
    exif = Image.Exif()
    exif[0x010F] = "SynthCam"  # Make
    exif[0x0110] = "M1-Test"  # Model
    exif_ifd = exif.get_ifd(0x8769)
    exif_ifd[0x9003] = "2024:07:15 12:00:00"  # DateTimeOriginal
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _tiff_dng_template_bytes() -> bytes:
    """Build valid 8x8 TIFF carrying DNGVersion tag (0xC612) recognized as DNG."""
    buf = io.BytesIO()
    img = Image.new("RGB", (8, 8), (60, 70, 80))
    exif = Image.Exif()
    exif[0x010F] = "SynthCam"
    exif[0xC612] = (1, 4, 0, 0)  # DNGVersion
    exif.get_ifd(0x8769)[0x9003] = "2024:07:15 12:00:00"
    img.save(buf, format="TIFF", exif=exif.tobytes())
    return buf.getvalue()


def _mp4_box(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), tag) + payload


def _mov_template_bytes() -> bytes:
    mac_sec = int((datetime(2024, 7, 15, 10, 0, 0, tzinfo=UTC) - _MAC_EPOCH_UTC).total_seconds())
    mvhd = struct.pack(">IIIIII", 0, mac_sec, mac_sec, 1000, 1000, 0x00010000) + b"\x00" * 76
    tkhd = struct.pack(">IIIIII", 0, mac_sec, mac_sec, 1, 0, 1000) + b"\x00" * 60
    mdhd = struct.pack(">IIIII", 0, mac_sec, mac_sec, 1000, 1000) + b"\x55\xc4\x00\x00"
    moov = _mp4_box(
        b"moov",
        _mp4_box(b"mvhd", mvhd)
        + _mp4_box(b"trak", _mp4_box(b"tkhd", tkhd) + _mp4_box(b"mdia", _mp4_box(b"mdhd", mdhd))),
    )
    ftyp = _mp4_box(b"ftyp", b"mp42\x00\x00\x02\x00mp42isom")
    return ftyp + moov + _mp4_box(b"mdat", b"\x00" * 8)


_XMP_TEMPLATE_BYTES = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
    b' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
    b'  <rdf:Description rdf:about="" '
    b'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/">\n'
    b"   <photoshop:DateCreated>2024-07-15T12:00:00+02:00</photoshop:DateCreated>\n"
    b"  </rdf:Description>\n"
    b" </rdf:RDF>\n"
    b"</x:xmpmeta>\n"
)


def generate_synthetic_archive(dest_root: Path, count: int = 100_000) -> dict[str, int]:
    """Create EVALS §3 archive tree (75% photo, 10% video, 5% RAW+XMP, 5% approx, 5% legacy)."""
    dest_root.mkdir(parents=True, exist_ok=True)
    jpg_bytes = _jpeg_template_bytes()
    dng_bytes = _tiff_dng_template_bytes()
    mov_bytes = _mov_template_bytes()

    corrupt_count = min(10, max(1, count // 200))
    valid_target = max(0, count - corrupt_count)

    n_canon_photo = int(valid_target * 0.75)
    n_video = int(valid_target * 0.10)
    n_raw = int(valid_target * 0.05)
    n_approx = int(valid_target * 0.05)
    n_legacy = valid_target - (n_canon_photo + n_video + n_raw + n_approx)

    created_dirs: set[Path] = set()

    def _write_fast(path: Path, payload: bytes) -> None:
        parent = path.parent
        if parent not in created_dirs:
            parent.mkdir(parents=True, exist_ok=True)
            created_dirs.add(parent)
        with path.open("wb") as fh:
            fh.write(payload)

    for i in range(n_canon_photo):
        year = 2008 + (i % 19)
        month = (i // 19) % 12 + 1
        day = (i // (19 * 12)) % 28 + 1
        sec = i % 60
        minute = (i // 60) % 60
        hour = (i // 3600) % 24
        stem = f"{year:04d}-{month:02d}-{day:02d} ({hour:02d}-{minute:02d}-{sec:02d})_{i:06d}"
        p = (
            dest_root
            / f"{year:04d}"
            / UKRAINIAN_MONTHS[month]
            / f"{year:04d}-{month:02d}-{day:02d}"
            / f"{stem}.jpg"
        )
        _write_fast(p, jpg_bytes)

    for i in range(n_video):
        year = 2015 + (i % 12)
        month = (i % 12) + 1
        day = (i // 12) % 28 + 1
        sec = i % 60
        minute = (i // 60) % 60
        stem = f"{year:04d}-{month:02d}-{day:02d} (14-{minute:02d}-{sec:02d})_{i:05d}"
        p = (
            dest_root
            / f"{year:04d}"
            / UKRAINIAN_MONTHS[month]
            / f"{year:04d}-{month:02d}-{day:02d}"
            / f"{stem}.mp4"
        )
        _write_fast(p, mov_bytes)

    for i in range(n_raw):
        year = 2020 + (i % 6)
        month = (i % 12) + 1
        day = (i // 12) % 28 + 1
        sec = i % 60
        minute = (i // 60) % 60
        stem = f"{year:04d}-{month:02d}-{day:02d} (11-{minute:02d}-{sec:02d})_{i:05d}"
        folder = (
            dest_root
            / f"{year:04d}"
            / UKRAINIAN_MONTHS[month]
            / f"{year:04d}-{month:02d}-{day:02d}"
        )
        _write_fast(folder / f"{stem}.dng", dng_bytes)
        _write_fast(folder / f"{stem}.dng.xmp", _XMP_TEMPLATE_BYTES)

    for i in range(n_approx):
        if i % 4 == 0:
            seq = i // 4 + 1
            p = dest_root / "2008" / f"2008 ({seq:04d}).jpg"
        else:
            month = (i % 12) + 1
            seq = i + 1
            p = dest_root / "2009" / UKRAINIAN_MONTHS[month] / f"2009-{month:02d} ({seq:04d}).jpg"
        _write_fast(p, jpg_bytes)

    for i in range(n_legacy):
        p = dest_root / "Legacy_Albums" / f"album_{i // 100:03d}" / f"scan_{i:05d}.jpg"
        _write_fast(p, jpg_bytes)

    for i in range(corrupt_count):
        p = dest_root / "Legacy_Albums" / "corrupted" / f"bad_{i:02d}.jpg"
        _write_fast(p, b"corrupt-truncated-jpeg")

    return {
        "total_media": count,
        "canon_photo": n_canon_photo,
        "video": n_video,
        "raw": n_raw,
        "approx": n_approx,
        "legacy": n_legacy,
        "corrupted": corrupt_count,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate NFR-1 synthetic archive fixture tree.")
    parser.add_argument("--dest", type=Path, required=True, help="Output directory path.")
    parser.add_argument("--count", type=int, default=100_000, help="Total media file count.")
    args = parser.parse_args(argv)
    summary = generate_synthetic_archive(args.dest, count=args.count)
    print(f"Generated synthetic archive: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
