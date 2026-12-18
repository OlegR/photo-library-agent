"""Unit tests for 4 KB pure-Python MagicBytes prefilter & defusedxml XMP guard."""

from __future__ import annotations

from pathlib import Path

import pytest

from photo_library_agent.tools.magic_bytes import (
    ALLOWED_MEDIA_EXTS,
    inspect_magic_bytes,
    verify_exiftool_container_match,
)
from tests.fixtures.synthetic import (
    make_ftyp_header,
    write_synthetic_heic,
    write_synthetic_jpeg,
    write_synthetic_png,
    write_synthetic_tiff,
    write_synthetic_xmp,
)


def test_all_18_allowed_extensions_pass_with_valid_headers(tmp_path: Path) -> None:
    assert len(ALLOWED_MEDIA_EXTS) == 18

    valid_samples: dict[str, Path] = {
        ".jpg": write_synthetic_jpeg(tmp_path / "a.jpg"),
        ".jpeg": write_synthetic_jpeg(tmp_path / "a.jpeg"),
        ".png": write_synthetic_png(tmp_path / "a.png"),
        ".tiff": write_synthetic_tiff(tmp_path / "a.tiff"),
        ".tif": write_synthetic_tiff(tmp_path / "a.tif"),
        ".heic": write_synthetic_heic(tmp_path / "a.heic"),
        ".heif": write_synthetic_heic(tmp_path / "a.heif"),
    }

    raw_bytes = b"II*\x00\x08\x00\x00\x00"
    for ext in (".cr2", ".nef", ".arw", ".dng"):
        p = tmp_path / f"raw{ext}"
        p.write_bytes(raw_bytes)
        valid_samples[ext] = p

    iso_samples = {
        ".mov": make_ftyp_header(b"qt  ", (b"qt  ",)),
        ".mp4": make_ftyp_header(b"iso5", (b"mp42", b"isom")),
        ".m4v": make_ftyp_header(b"M4V ", (b"mp42", b"isom")),
        ".3gp": make_ftyp_header(b"3gp4", (b"isom",)),
    }
    for ext, hdr in iso_samples.items():
        p = tmp_path / f"vid{ext}"
        p.write_bytes(hdr)
        valid_samples[ext] = p

    avi_p = tmp_path / "clip.avi"
    avi_p.write_bytes(b"RIFF\x24\x00\x00\x00AVI LIST")
    valid_samples[".avi"] = avi_p

    mpg_p = tmp_path / "clip.mpg"
    mpg_p.write_bytes(b"\x00\x00\x01\xb3\x44\x00\x04\x00")  # MPEG ES sync
    valid_samples[".mpg"] = mpg_p

    mpeg_p = tmp_path / "clip.mpeg"
    ts_pkt = bytearray(380)
    ts_pkt[0] = 0x47
    ts_pkt[188] = 0x47
    ts_pkt[376] = 0x47
    mpeg_p.write_bytes(bytes(ts_pkt))
    valid_samples[".mpeg"] = mpeg_p

    assert set(valid_samples.keys()) == ALLOWED_MEDIA_EXTS
    for ext, path in valid_samples.items():
        res = inspect_magic_bytes(path)
        assert res.status == "ok", f"{ext} failed: {res}"

    # BigTIFF header passes 4 KB TIFF prefilter
    bigtiff = tmp_path / "big.tiff"
    bigtiff.write_bytes(b"II+\x00\x08\x00\x00\x00")
    assert inspect_magic_bytes(bigtiff).status == "ok"


def test_disguised_and_excluded_formats_route_to_unsupported(tmp_path: Path) -> None:
    webp_bytes = b"RIFF\x18\x00\x00\x00WEBPVP8 "
    (tmp_path / "meme.jpg").write_bytes(webp_bytes)
    assert inspect_magic_bytes(tmp_path / "meme.jpg").status == "unsupported"

    png_as_jpg = write_synthetic_png(tmp_path / "banner.jpg")
    assert inspect_magic_bytes(png_as_jpg).status == "unsupported"

    jpg_as_png = write_synthetic_jpeg(tmp_path / "pic.png")
    assert inspect_magic_bytes(jpg_as_png).status == "unsupported"

    mp4_as_heic = tmp_path / "fake.heic"
    mp4_as_heic.write_bytes(make_ftyp_header(b"mp42", (b"isom",)))
    assert inspect_magic_bytes(mp4_as_heic).status == "unsupported"

    heic_as_mp4 = write_synthetic_heic(tmp_path / "fake.mp4")
    assert inspect_magic_bytes(heic_as_mp4).status == "unsupported"

    for name in ("anim.webp", "clip.gif", "edit.aae", "vid.mkv", "cam.raf", "download.partial"):
        p = tmp_path / name
        p.write_bytes(b"payload")
        assert inspect_magic_bytes(p).status == "unsupported"

    # Non-XMP XML root -> unsupported
    html_xmp = tmp_path / "wrong_root.xmp"
    html_xmp.write_text("<html><body/></html>", encoding="utf-8")
    assert inspect_magic_bytes(html_xmp).status == "unsupported"


def test_zero_byte_truncated_xxe_and_oversized_xmp_route_to_corrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_jpg = tmp_path / "empty.jpg"
    empty_jpg.write_bytes(b"")
    assert inspect_magic_bytes(empty_jpg).status == "corrupted"

    trunc_jpg = tmp_path / "trunc.jpg"
    trunc_jpg.write_bytes(b"\xff\xd8")
    assert inspect_magic_bytes(trunc_jpg).status == "corrupted"

    bad_ftyp = tmp_path / "bad_box.mp4"
    bad_ftyp.write_bytes((4).to_bytes(4, "big") + b"ftypisom")
    assert inspect_magic_bytes(bad_ftyp).status == "corrupted"

    short_ts = tmp_path / "short_ts.mpeg"
    short_ts.write_bytes(b"\x47" + b"\x00" * 100)
    assert inspect_magic_bytes(short_ts).status == "corrupted"

    garbage_jpg = tmp_path / "garbage.jpg"
    garbage_jpg.write_bytes(b"\x01\x02\x03\x04\x05\x06\x07\x08")
    assert inspect_magic_bytes(garbage_jpg).status == "corrupted"

    valid_xmp = write_synthetic_xmp(tmp_path / "good.xmp")
    assert inspect_magic_bytes(valid_xmp).status == "ok"

    bad_xml = tmp_path / "broken.xmp"
    bad_xml.write_text("<x:xmpmeta><unclosed>", encoding="utf-8")
    assert inspect_magic_bytes(bad_xml).status == "corrupted"

    xxe_xmp = tmp_path / "xxe.xmp"
    xxe_xmp.write_text(
        '<?xml version="1.0"?>'
        '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF>&xxe;</rdf:RDF></x:xmpmeta>',
        encoding="utf-8",
    )
    assert inspect_magic_bytes(xxe_xmp).status == "corrupted"

    # Oversized XMP DoS protection
    import photo_library_agent.tools.magic_bytes as mb

    monkeypatch.setattr(mb, "MAX_XMP_BYTES", 64)
    big_xmp = write_synthetic_xmp(tmp_path / "huge.xmp")
    res_big = inspect_magic_bytes(big_xmp)
    assert res_big.status == "corrupted" and res_big.reason == "oversized_xmp"


def test_exiftool_deep_tiff_raw_match() -> None:
    assert verify_exiftool_container_match(".nef", {"File:FileTypeExtension": "NEF"})
    assert not verify_exiftool_container_match(".cr2", {"File:FileTypeExtension": "NEF"})
    assert verify_exiftool_container_match(
        ".dng", {"File:FileTypeExtension": "TIF", "IFD0:DNGVersion": "1.4.0.0"}
    )
    assert not verify_exiftool_container_match(
        ".tif", {"File:FileTypeExtension": "TIF", "IFD0:DNGVersion": "1.4.0.0"}
    )
