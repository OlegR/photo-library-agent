"""Pure-Python synthetic media & workspace builders inside tmp_path (zero repo binaries)."""

from __future__ import annotations

import hashlib
import io
import struct
import subprocess
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from PIL import Image

from photo_library_agent.config import RuntimeConfig

_MAC_EPOCH_UTC = datetime(1904, 1, 1, 0, 0, 0, tzinfo=UTC)


def _synthetic_image(
    size: tuple[int, int],
    color: tuple[int, int, int] | tuple[int, int, int, int],
    *,
    mode: str = "RGB",
    textured: bool = True,
) -> Image.Image:
    """Create deterministic textured RGB image keyed by (size, color) for M1.1/M1.2 parity."""
    is_opaque_rgb = mode == "RGB" and not (len(color) == 4 and color[3] < 255)
    if not is_opaque_rgb or color[:3] == (0, 0, 0) or not textured:
        return Image.new(mode, size, color)  # type: ignore[arg-type]

    w, h = size
    seed_bytes = hashlib.blake2b(
        f"{w}x{h}:{color[0]},{color[1]},{color[2]}".encode("ascii"), digest_size=8
    ).digest()
    rng = np.random.default_rng(int.from_bytes(seed_bytes, "big"))
    base = np.array(color[:3], dtype=np.int16).reshape((1, 1, 3))
    yy, xx = np.indices((h, w))
    checker = (((yy + xx) % 2) * 2 - 1) * 44
    noise = rng.integers(-55, 56, size=(h, w, 3), dtype=np.int16)
    arr = np.clip(base + checker[:, :, None] + noise, 16, 239).astype(np.uint8)
    return Image.fromarray(arr, mode="RGB")


def make_workspace_config(
    tmp_path: Path, *, batch_tz: str | None = "+02:00", vlm_enabled: bool = False
) -> RuntimeConfig:
    """Create isolated archive, staging, and data directories inside tmp_path."""
    archive = tmp_path / "archive"
    staging = tmp_path / "staging"
    data = tmp_path / "data"
    archive.mkdir(parents=True, exist_ok=True)
    (staging / "_inbox").mkdir(parents=True, exist_ok=True)
    (staging / "_needs_date").mkdir(parents=True, exist_ok=True)
    (staging / "_review").mkdir(parents=True, exist_ok=True)
    data.mkdir(parents=True, exist_ok=True)
    return RuntimeConfig(
        archive_root=archive,
        staging_root=staging,
        data_dir=data,
        batch_tz=batch_tz,
        vlm_enabled=vlm_enabled,
    )


def seed_exif_tags(path: Path, tags: Mapping[str, str]) -> Path:
    """Run direct ExifTool metadata injection for synthetic test fixture creation."""
    cmd = ["exiftool", "-n", "-overwrite_original"]
    for key, val in tags.items():
        cmd.append(f"-{key}={val}")
    cmd.append(str(path))
    subprocess.run(cmd, capture_output=True, text=True, check=True)
    return path


def _build_apple_makernote(
    *,
    content_id: str | None = None,
    capture_type: int | None = None,
) -> bytes:
    """Construct minimal valid Apple iOS MakerNote binary IFD for real ExifTool parsing."""
    header = b"Apple iOS\x00\x00\x01MM"
    entries: list[tuple[int, int, int, bytes]] = []
    if content_id is not None:
        raw = content_id.encode("ascii") + b"\x00"
        entries.append((0x0011, 2, len(raw), raw))
    if capture_type is not None:
        entries.append((0x0014, 3, 1, struct.pack(">HH", capture_type, 0)))
    data_offset = len(header) + 2 + 12 * len(entries)
    out = bytearray(header + struct.pack(">H", len(entries)))
    extra = bytearray()
    for tag, typ, cnt, val in sorted(entries):
        if len(val) <= 4:
            out += struct.pack(">HHI", tag, typ, cnt) + val.ljust(4, b"\x00")
        else:
            out += struct.pack(">HHII", tag, typ, cnt, data_offset + len(extra))
            extra += val + (b"\x00" if len(val) % 2 else b"")
    return bytes(out + extra)


def _exif_bytes_with_apple(content_id: str | None, capture_type: int | None) -> bytes | None:
    if content_id is None and capture_type is None:
        return None
    exif = Image.Exif()
    exif.get_ifd(0x8769)[0x927C] = _build_apple_makernote(
        content_id=content_id, capture_type=capture_type
    )
    return exif.tobytes()


def write_synthetic_jpeg(
    path: Path,
    size: tuple[int, int] = (8, 8),
    color: tuple[int, int, int] = (40, 120, 200),
    tags: Mapping[str, str] | None = None,
    *,
    apple_content_id: str | None = None,
    apple_capture_type: int | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    exif_bytes = _exif_bytes_with_apple(apple_content_id, apple_capture_type)
    img = _synthetic_image(size, color)
    if exif_bytes is not None:
        img.save(path, format="JPEG", exif=exif_bytes)
    else:
        img.save(path, format="JPEG")
    if tags:
        seed_exif_tags(path, tags)
    return path


def write_synthetic_png(
    path: Path,
    size: tuple[int, int] = (8, 8),
    color: tuple[int, int, int] | tuple[int, int, int, int] = (10, 200, 30),
    mode: str = "RGB",
    tags: Mapping[str, str] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _synthetic_image(size, color, mode=mode).save(path, format="PNG")
    if tags:
        seed_exif_tags(path, tags)
    return path


def write_synthetic_tiff(
    path: Path,
    size: tuple[int, int] = (8, 8),
    color: tuple[int, int, int] = (90, 90, 90),
    tags: Mapping[str, str] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _synthetic_image(size, color).save(path, format="TIFF")
    if tags:
        seed_exif_tags(path, tags)
    return path


def write_synthetic_dng(
    path: Path,
    size: tuple[int, int] = (16, 12),
    tags: Mapping[str, str] | None = None,
    *,
    preview_size: tuple[int, int] | None = None,
    preview_color: tuple[int, int, int] = (120, 60, 30),
    preview_bytes: bytes | None = None,
) -> Path:
    """Write valid TIFF+DNGVersion stub with optional embedded SubIFD JPEG PreviewImage."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_preview = preview_bytes
    if raw_preview is None and preview_size is not None:
        buf = io.BytesIO()
        _synthetic_image(preview_size, preview_color).save(buf, format="JPEG")
        raw_preview = buf.getvalue()

    if raw_preview is None:
        Image.new("RGB", size, (70, 80, 90)).save(path, format="TIFF")
    else:
        w, h = size
        raw_pixels = b"\x40" * (w * h)
        pw, ph = preview_size or (64, 48)
        ifd0_count = 12
        ifd0_start = 8
        subifd_offset = ifd0_start + 2 + ifd0_count * 12 + 4
        subifd_count = 9
        raw_offset = subifd_offset + 2 + subifd_count * 12 + 4
        jpeg_offset = raw_offset + len(raw_pixels)

        def _entry(tag: int, typ: int, cnt: int, val_or_bytes: int | bytes) -> bytes:
            if isinstance(val_or_bytes, int):
                return struct.pack("<HHII", tag, typ, cnt, val_or_bytes)
            return struct.pack("<HHI", tag, typ, cnt) + val_or_bytes.ljust(4, b"\x00")

        ifd0 = (
            struct.pack("<H", ifd0_count)
            + b"".join(
                [
                    _entry(254, 4, 1, 0),
                    _entry(256, 4, 1, w),
                    _entry(257, 4, 1, h),
                    _entry(258, 3, 1, 8),
                    _entry(259, 3, 1, 1),
                    _entry(262, 3, 1, 1),
                    _entry(273, 4, 1, raw_offset),
                    _entry(277, 3, 1, 1),
                    _entry(278, 4, 1, h),
                    _entry(279, 4, 1, len(raw_pixels)),
                    _entry(330, 4, 1, subifd_offset),
                    _entry(50706, 1, 4, b"\x01\x04\x00\x00"),
                ]
            )
            + struct.pack("<I", 0)
        )
        subifd = (
            struct.pack("<H", subifd_count)
            + b"".join(
                [
                    _entry(254, 4, 1, 1),
                    _entry(256, 4, 1, pw),
                    _entry(257, 4, 1, ph),
                    _entry(259, 3, 1, 7),
                    _entry(262, 3, 1, 6),
                    _entry(273, 4, 1, jpeg_offset),
                    _entry(277, 3, 1, 3),
                    _entry(278, 4, 1, ph),
                    _entry(279, 4, 1, len(raw_preview)),
                ]
            )
            + struct.pack("<I", 0)
        )
        path.write_bytes(
            b"II*\x00" + struct.pack("<I", ifd0_start) + ifd0 + subifd + raw_pixels + raw_preview
        )

    all_tags = {"IFD0:DNGVersion": "1 4 0 0"} if raw_preview is None else {}
    if tags:
        all_tags.update(tags)
    if all_tags:
        seed_exif_tags(path, all_tags)
    return path


def write_synthetic_heic(
    path: Path,
    size: tuple[int, int] = (8, 8),
    color: tuple[int, int, int] = (220, 80, 40),
    tags: Mapping[str, str] | None = None,
    *,
    apple_content_id: str | None = None,
    apple_capture_type: int | None = None,
) -> Path:
    import pillow_heif

    pillow_heif.register_heif_opener()
    path.parent.mkdir(parents=True, exist_ok=True)
    exif_bytes = _exif_bytes_with_apple(apple_content_id, apple_capture_type)
    img = _synthetic_image(size, color)
    if exif_bytes is not None:
        img.save(path, format="HEIF", exif=exif_bytes)
    else:
        img.save(path, format="HEIF")
    if tags:
        seed_exif_tags(path, tags)
    return path


def make_ftyp_header(major: bytes, compat: tuple[bytes, ...] = ()) -> bytes:
    """Build minimal ISO BMFF ftyp box bytes for pure-Python header tests."""
    payload = major + b"\x00\x00\x00\x00" + b"".join(compat)
    total_size = 8 + len(payload)
    return total_size.to_bytes(4, "big") + b"ftyp" + payload


def _mp4_box(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), tag) + payload


def write_synthetic_video_iso(
    path: Path,
    *,
    major_brand: bytes = b"qt  ",
    compat_brands: bytes = b"qt  ",
    duration_sec: int = 2,
    creation_utc: datetime | None = datetime(2026, 12, 1, 17, 2, 11, tzinfo=UTC),
    tags: Mapping[str, str] | None = None,
) -> Path:
    """Build minimal valid MOV/MP4/3GP ISO BMFF container with moov/trak/mdia/mdat."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mac_sec = (
        max(0, int((creation_utc.astimezone(UTC) - _MAC_EPOCH_UTC).total_seconds()))
        if creation_utc is not None
        else 0
    )
    timescale = 1000
    dur_units = int(duration_sec * timescale)
    mvhd = (
        struct.pack(">IIIIII", 0, mac_sec, mac_sec, timescale, dur_units, 0x00010000) + b"\x00" * 76
    )
    tkhd = struct.pack(">IIIIII", 0, mac_sec, mac_sec, 1, 0, dur_units) + b"\x00" * 60
    mdhd = struct.pack(">IIIII", 0, mac_sec, mac_sec, timescale, dur_units) + b"\x55\xc4\x00\x00"
    moov = _mp4_box(
        b"moov",
        _mp4_box(b"mvhd", mvhd)
        + _mp4_box(b"trak", _mp4_box(b"tkhd", tkhd) + _mp4_box(b"mdia", _mp4_box(b"mdhd", mdhd))),
    )
    ftyp = _mp4_box(b"ftyp", major_brand + b"\x00\x00\x02\x00" + compat_brands)
    path.write_bytes(ftyp + moov + _mp4_box(b"mdat", b"\x00" * 16))
    if tags:
        seed_exif_tags(path, tags)
    return path


def write_synthetic_avi(
    path: Path,
    *,
    width: int = 64,
    height: int = 48,
    idit_date: str | None = None,
) -> Path:
    """Build minimal valid RIFF AVI container optionally embedding RIFF:DateTimeOriginal (IDIT)."""
    path.parent.mkdir(parents=True, exist_ok=True)

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        pad = b"\x00" if len(payload) % 2 == 1 else b""
        return tag + struct.pack("<I", len(payload)) + payload + pad

    avih = struct.pack("<14I", 33333, 0, 0, 0, 30, 0, 1, 0, width, height, 0, 0, 0, 0)
    hdrl = _chunk(b"LIST", b"hdrl" + _chunk(b"avih", avih))
    extra = b""
    if idit_date is not None:
        idit_bytes = idit_date.encode("ascii") + b"\n\x00"
        extra = _chunk(b"LIST", b"INFO" + _chunk(b"IDIT", idit_bytes))
    path.write_bytes(_chunk(b"RIFF", b"AVI " + hdrl + extra))
    return path


def write_synthetic_mpeg(path: Path) -> Path:
    """Build minimal valid MPEG-1 PS container recognizable by magic_bytes and ExifTool."""
    path.parent.mkdir(parents=True, exist_ok=True)
    seq = bytes.fromhex("000001b301001012ffffe020") + bytes.fromhex("000001b7")
    ps = bytes.fromhex("000001ba2100010001800001") + seq
    path.write_bytes(ps)
    return path


def write_synthetic_mp4_with_ffmpeg(
    path: Path,
    *,
    width: int = 320,
    height: int = 240,
    duration_sec: float = 2.0,
    color: str = "blue",
    tags: Mapping[str, str] | None = None,
) -> Path:
    """Create a real playable MP4 video via ffmpeg for VideoAdapter tests."""
    path.parent.mkdir(parents=True, exist_ok=True)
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
            f"color=c={color}:s={width}x{height}:d={duration_sec}",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    if tags:
        seed_exif_tags(path, tags)
    return path


def write_synthetic_xmp(path: Path, date_created: str = "2026-12-01T19:02:11+02:00") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description rdf:about="" '
        'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/">\n'
        f"   <photoshop:DateCreated>{date_created}</photoshop:DateCreated>\n"
        "  </rdf:Description>\n"
        " </rdf:RDF>\n"
        "</x:xmpmeta>\n"
    )
    path.write_text(content, encoding="utf-8")
    return path
