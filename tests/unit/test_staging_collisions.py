"""Unit tests for staging filename collision & NFC().casefold() parity (AUD-008)."""

from __future__ import annotations

import unicodedata
from pathlib import Path

import pytest

from photo_library_agent.contracts import normalize_nfc_casefold
from photo_library_agent.pipeline.naming import resolve_staging_path


def test_staging_collision_prefix_and_numbered_suffixes(tmp_path: Path) -> None:
    review_dir = tmp_path / "_review" / "corrupted"
    review_dir.mkdir(parents=True)
    reserved: set[str] = set()
    sha_zero = "e3b0c44298fc1c149afbf4c8996fb924" + "0" * 32

    p1 = resolve_staging_path(review_dir, "IMG_0001.jpg", sha_zero, reserved)
    p2 = resolve_staging_path(review_dir, "IMG_0001.jpg", sha_zero, reserved)
    p3 = resolve_staging_path(review_dir, "IMG_0001.jpg", sha_zero, reserved)

    assert p1.name == "IMG_0001.jpg"
    assert p2.name == "IMG_0001__e3b0c4.jpg"
    assert p3.name == "IMG_0001__e3b0c4_01.jpg"


def test_staging_collision_casefold_and_nfc_nfd_parity(tmp_path: Path) -> None:
    dest = tmp_path / "_review" / "duplicates"
    dest.mkdir(parents=True)
    # Pre-existing file on disk using NFD + mixed case
    existing_nfd = unicodedata.normalize("NFD", "Фото_Тест.JPG")
    (dest / existing_nfd).write_bytes(b"existing")

    reserved: set[str] = set()
    sha1 = "a1b2c3" + "0" * 58
    nfc_lower = unicodedata.normalize("NFC", "фото_тест.jpg")
    p1 = resolve_staging_path(dest, nfc_lower, sha1, reserved)
    assert p1.name == "фото_тест__a1b2c3.jpg"

    # Also verify case-only collision via reserved_keys with unresolved vs resolved dest_dir
    reserved2 = {normalize_nfc_casefold(str((dest / "Photo.jpg").resolve(strict=False)))}
    p2 = resolve_staging_path(dest, "photo.jpg", "deadbeef" + "0" * 56, reserved2)
    assert p2.name == "photo__deadbe.jpg"


def test_bound_xmp_collision_inheritance(tmp_path: Path) -> None:
    dest = tmp_path / "_review" / "variants"
    dest.mkdir(parents=True)
    reserved: set[str] = set()
    parent1 = resolve_staging_path(dest, "DSC_002.nef", "111111" + "0" * 58, reserved)
    xmp1 = resolve_staging_path(dest, f"{parent1.name}.xmp", "aaaa11" + "0" * 58, reserved)
    parent2 = resolve_staging_path(dest, "DSC_002.nef", "222222" + "0" * 58, reserved)
    xmp2 = resolve_staging_path(dest, f"{parent2.name}.xmp", "bbbb22" + "0" * 58, reserved)

    assert parent1.name == "DSC_002.nef"
    assert xmp1.name == "DSC_002.nef.xmp"
    assert parent2.name == "DSC_002__222222.nef"
    assert xmp2.name == "DSC_002__222222.nef.xmp"


def test_staging_collision_real_case_insensitive_fs(tmp_path: Path) -> None:
    """Verify collision resolver on kernel-level case-insensitive FS (APFS & ext4 -O casefold)."""
    probe = tmp_path / "CaseProbe.txt"
    probe.write_bytes(b"probe")
    if not (tmp_path / "caseprobe.txt").exists():
        pytest.skip("Host filesystem is case-sensitive; covered on APFS & Linux casefold CI step.")

    dest = tmp_path / "_review" / "duplicates"
    dest.mkdir(parents=True)
    existing = dest / "Фото_APFS.JPG"
    existing.write_bytes(b"original-content")

    reserved: set[str] = set()
    sha_new = "cafebabe" + "0" * 56
    candidate = resolve_staging_path(dest, "фото_apfs.jpg", sha_new, reserved)
    assert candidate.name == "фото_apfs__cafeba.jpg"
    candidate.write_bytes(b"new-content")
    assert existing.read_bytes() == b"original-content"
    assert candidate.read_bytes() == b"new-content"
