"""Compact 4 KB pure-Python magic-bytes prefilter & defusedxml guard (SIMP-003, DEC-046)."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from xml.etree.ElementTree import ParseError

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as DefusedET

PHOTO_SELF_CONTAINED_EXTS = frozenset({".jpg", ".jpeg", ".heic", ".heif", ".png", ".tiff", ".tif"})
RAW_EXTS = frozenset({".cr2", ".nef", ".arw", ".dng"})
PHOTO_EXTS = PHOTO_SELF_CONTAINED_EXTS | RAW_EXTS

VIDEO_SELF_CONTAINED_EXTS = frozenset({".mov", ".mp4", ".m4v", ".3gp"})
VIDEO_LEGACY_EXTS = frozenset({".avi", ".mpg", ".mpeg"})
VIDEO_EXTS = VIDEO_SELF_CONTAINED_EXTS | VIDEO_LEGACY_EXTS

ALLOWED_MEDIA_EXTS = PHOTO_EXTS | VIDEO_EXTS
MAX_XMP_BYTES = 10 * 1024 * 1024  # 10 MiB DoS cap for untrusted XMP files

_TIFF_MAGICS = (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")
_HEIC_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"})
_MP4_BRAND_PREFIXES = (b"mp4", b"isom", b"iso2", b"iso5", b"iso6", b"avc1", b"dash", b"mp71")
_EXIFTOOL_EXT_MAP: dict[str, frozenset[str]] = {
    ".jpg": frozenset({"JPG", "JPEG"}),
    ".jpeg": frozenset({"JPG", "JPEG"}),
    ".png": frozenset({"PNG"}),
    ".heic": frozenset({"HEIC", "HEIF"}),
    ".heif": frozenset({"HEIC", "HEIF"}),
    ".tiff": frozenset({"TIF", "TIFF"}),
    ".tif": frozenset({"TIF", "TIFF"}),
    ".cr2": frozenset({"CR2"}),
    ".nef": frozenset({"NEF"}),
    ".arw": frozenset({"ARW"}),
    ".dng": frozenset({"DNG", "TIF", "TIFF"}),
    ".mov": frozenset({"MOV"}),
    ".mp4": frozenset({"MP4"}),
    ".m4v": frozenset({"M4V", "MP4"}),
    ".3gp": frozenset({"3GP", "3G2"}),
    ".avi": frozenset({"AVI"}),
    ".mpg": frozenset({"MPG", "MPEG", "M2P", "M2T", "TS"}),
    ".mpeg": frozenset({"MPG", "MPEG", "M2P", "M2T", "TS"}),
}


@dataclass(frozen=True, slots=True)
class MagicInspectionResult:
    """Result of Stage 1 4 KB prefilter / restricted XMP check."""

    status: Literal["ok", "corrupted", "unsupported"]
    ext: str
    kind: Literal["photo", "video", "xmp", "other"]
    reason: str = ""


def _read_regular_bounded(path: Path, max_bytes: int) -> tuple[bytes | None, str | None]:
    """Read up to max_bytes from a regular non-symlink file safely (O_NOFOLLOW + fstat)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        return None, f"unreadable_file: {exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "non_regular_file"
        if st.st_size > max_bytes:
            return None, "file_exceeds_max_bytes"
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(max_bytes + 1)
            fd = -1
        if len(data) > max_bytes:
            return None, "file_exceeds_max_bytes"
        return data, None
    except OSError as exc:
        return None, f"unreadable_file: {exc}"
    finally:
        if fd >= 0:
            os.close(fd)


def _looks_like_other_container(header: bytes) -> bool:
    if header.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")):
        return True
    if header.startswith((b"\x1a\x45\xdf\xa3", b"%PDF", b"PK\x03\x04", b"<?xml")):
        return True
    if header[:4] in _TIFF_MAGICS or header[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return True
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] in (b"WEBP", b"AVI ", b"WAVE"):
        return True
    return len(header) >= 12 and header[4:8] == b"ftyp"


def _inspect_xmp(path: Path) -> MagicInspectionResult:
    raw, err = _read_regular_bounded(path, MAX_XMP_BYTES)
    if err == "file_exceeds_max_bytes":
        return MagicInspectionResult("corrupted", ".xmp", "xmp", "oversized_xmp")
    if err == "non_regular_file":
        return MagicInspectionResult("unsupported", ".xmp", "xmp", "non_regular_file")
    if raw is None:
        return MagicInspectionResult("corrupted", ".xmp", "xmp", err or "unreadable_xmp")
    if not raw.strip():
        return MagicInspectionResult("corrupted", ".xmp", "xmp", "empty_xmp")
    try:
        root = DefusedET.fromstring(raw)
    except (DefusedXmlException, ParseError, ValueError) as exc:
        return MagicInspectionResult("corrupted", ".xmp", "xmp", f"malformed_xml: {exc}")
    local_name = root.tag.rsplit("}", 1)[-1]
    if local_name not in {"xmpmeta", "RDF"}:
        return MagicInspectionResult("unsupported", ".xmp", "xmp", f"unexpected_root:{local_name}")
    return MagicInspectionResult("ok", ".xmp", "xmp", "valid_xmp")


def _check_isobmff_brands(ext: str, header: bytes) -> MagicInspectionResult:
    kind: Literal["photo", "video"] = "photo" if ext in PHOTO_EXTS else "video"
    if len(header) < 12:
        return MagicInspectionResult("corrupted", ext, kind, "truncated_isobmff")
    if header[4:8] != b"ftyp":
        if _looks_like_other_container(header):
            return MagicInspectionResult("unsupported", ext, kind, "container_extension_mismatch")
        return MagicInspectionResult("corrupted", ext, kind, "invalid_isobmff_header")

    box_size = int.from_bytes(header[0:4], "big")
    if box_size < 12:
        return MagicInspectionResult("corrupted", ext, kind, "invalid_ftyp_box")

    box_end = min(box_size, len(header))
    brands = {header[8:12]} | {header[i : i + 4] for i in range(16, box_end - 3, 4)}
    is_heif_brand = bool(brands & _HEIC_BRANDS)

    if ext in {".heic", ".heif"}:
        ok = is_heif_brand
    elif ext == ".mov":
        ok = b"qt  " in brands and not is_heif_brand
    elif ext == ".mp4":
        ok = not is_heif_brand and any(b.startswith(_MP4_BRAND_PREFIXES) for b in brands)
    elif ext == ".m4v":
        ok = not is_heif_brand and (
            b"M4V " in brands or any(b.startswith((b"mp4", b"isom")) for b in brands)
        )
    else:  # .3gp
        ok = not is_heif_brand and any(b.startswith((b"3gp", b"3g2")) for b in brands)

    if ok:
        return MagicInspectionResult("ok", ext, kind, "matched_ftyp")
    return MagicInspectionResult("unsupported", ext, kind, "container_extension_mismatch")


def inspect_magic_bytes(path: Path) -> MagicInspectionResult:
    """Inspect 4 KB file header (or restricted bounded XML for .xmp) against extension."""
    ext = path.suffix.lower()
    if ext == ".xmp":
        return _inspect_xmp(path)
    if ext not in ALLOWED_MEDIA_EXTS:
        return MagicInspectionResult("unsupported", ext, "other", "excluded_extension")

    kind: Literal["photo", "video"] = "photo" if ext in PHOTO_EXTS else "video"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        return MagicInspectionResult("corrupted", ext, kind, f"unreadable_file: {exc}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return MagicInspectionResult("unsupported", ext, kind, "non_regular_file")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            header = fh.read(4096)
    except OSError as exc:
        return MagicInspectionResult("corrupted", ext, kind, f"unreadable_file: {exc}")
    finally:
        if fd >= 0:
            os.close(fd)

    if not header:
        return MagicInspectionResult("corrupted", ext, kind, "empty_file")

    if ext in {".heic", ".heif", ".mov", ".mp4", ".m4v", ".3gp"}:
        return _check_isobmff_brands(ext, header)

    if ext in {".jpg", ".jpeg"}:
        if len(header) < 3:
            return MagicInspectionResult("corrupted", ext, kind, "truncated_header")
        matched = header.startswith(b"\xff\xd8\xff")
    elif ext == ".png":
        if len(header) < 8:
            return MagicInspectionResult("corrupted", ext, kind, "truncated_header")
        matched = header.startswith(b"\x89PNG\r\n\x1a\n")
    elif ext in {".tiff", ".tif", ".cr2", ".nef", ".arw", ".dng"}:
        if len(header) < 4:
            return MagicInspectionResult("corrupted", ext, kind, "truncated_header")
        matched = header[:4] in _TIFF_MAGICS
    elif ext == ".avi":
        if len(header) < 12:
            return MagicInspectionResult("corrupted", ext, kind, "truncated_header")
        matched = header[:4] == b"RIFF" and header[8:12] == b"AVI "
    else:  # .mpg, .mpeg
        if len(header) < 4:
            return MagicInspectionResult("corrupted", ext, kind, "truncated_header")
        is_ps_es = header[:4] in {b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"}
        is_ts = (
            len(header) >= 189
            and header[0] == 0x47
            and header[188] == 0x47
            and (len(header) < 377 or header[376] == 0x47)
        )
        matched = is_ps_es or is_ts

    if matched:
        return MagicInspectionResult("ok", ext, kind, "matched_magic")
    if _looks_like_other_container(header):
        return MagicInspectionResult("unsupported", ext, kind, "container_extension_mismatch")
    return MagicInspectionResult("corrupted", ext, kind, "invalid_header")


def verify_exiftool_container_match(ext: str, tags: Mapping[str, object]) -> bool:
    """Verify Stage 1 ExifTool FileTypeExtension / DNGVersion matches extension (DEC-046)."""
    ext_low = ext.lower()
    expected = _EXIFTOOL_EXT_MAP.get(ext_low)
    if expected is None:
        return False

    ft_ext = str(
        tags.get("File:FileTypeExtension")
        or tags.get("System:FileTypeExtension")
        or tags.get("FileTypeExtension")
        or ""
    ).upper()
    if not ft_ext or ft_ext not in expected:
        return False

    has_dng = bool(
        tags.get("IFD0:DNGVersion") or tags.get("ExifIFD:DNGVersion") or tags.get("DNGVersion")
    )
    if ext_low == ".dng":
        return ft_ext == "DNG" or has_dng
    return not (ext_low in {".tif", ".tiff"} and has_dng)
