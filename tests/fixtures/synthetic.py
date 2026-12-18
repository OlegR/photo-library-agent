"""Pure-Python synthetic media & workspace builders inside tmp_path (zero repo binaries)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from photo_library_agent.config import RuntimeConfig


def make_workspace_config(tmp_path: Path, *, batch_tz: str | None = "+02:00") -> RuntimeConfig:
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
    )


def write_synthetic_jpeg(path: Path, size: tuple[int, int] = (8, 8)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (40, 120, 200)).save(path, format="JPEG")
    return path


def write_synthetic_png(path: Path, size: tuple[int, int] = (8, 8)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (10, 200, 30)).save(path, format="PNG")
    return path


def write_synthetic_tiff(path: Path, size: tuple[int, int] = (8, 8)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (90, 90, 90)).save(path, format="TIFF")
    return path


def write_synthetic_heic(path: Path, size: tuple[int, int] = (8, 8)) -> Path:
    import pillow_heif

    pillow_heif.register_heif_opener()
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (220, 80, 40)).save(path, format="HEIF")
    return path


def make_ftyp_header(major: bytes, compat: tuple[bytes, ...] = ()) -> bytes:
    """Build minimal ISO BMFF ftyp box bytes for pure-Python header tests."""
    payload = major + b"\x00\x00\x00\x00" + b"".join(compat)
    total_size = 8 + len(payload)
    return total_size.to_bytes(4, "big") + b"ftyp" + payload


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
