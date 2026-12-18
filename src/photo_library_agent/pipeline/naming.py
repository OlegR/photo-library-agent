"""Canonical naming, Ukrainian months, NFC helpers, and staging collision resolution."""

from __future__ import annotations

import os
from pathlib import Path

from photo_library_agent.contracts import normalize_nfc, normalize_nfc_casefold

UKRAINIAN_MONTHS: dict[int, str] = {
    1: "01 Січень",
    2: "02 Лютий",
    3: "03 Березень",
    4: "04 Квітень",
    5: "05 Травень",
    6: "06 Червень",
    7: "07 Липень",
    8: "08 Серпень",
    9: "09 Вересень",
    10: "10 Жовтень",
    11: "11 Листопад",
    12: "12 Грудень",
}


def is_within_dir(path: Path, root: Path) -> bool:
    """Return True if resolved path resides strictly inside resolved root."""
    return path.resolve(strict=False).is_relative_to(root.resolve(strict=False))


def collect_existing_dir_keys(dest_dir: Path) -> set[str]:
    """Scan existing entries in resolved dest_dir into NFC().casefold() keys."""
    resolved_dir = dest_dir.resolve(strict=False)
    keys: set[str] = set()
    if not resolved_dir.exists():
        return keys
    with os.scandir(resolved_dir) as entries:
        for entry in entries:
            keys.add(normalize_nfc_casefold(str(resolved_dir / entry.name)))
    return keys


def resolve_staging_path(
    dest_dir: Path,
    filename: str,
    sha256: str,
    reserved_keys: set[str],
    existing_keys: set[str] | None = None,
) -> Path:
    """Resolve collision-safe path in flat _needs_date/ or _review/* (domain_rules.md §3).

    Tries <stem><ext>, then <stem>__<sha[:6]><ext>, then <stem>__<sha[:6]>_01<ext>, _02...
    Updates reserved_keys in place using NFC().casefold() for APFS parity.
    """
    resolved_dir = dest_dir.resolve(strict=False)
    disk_keys = (
        existing_keys if existing_keys is not None else collect_existing_dir_keys(resolved_dir)
    )
    all_taken = reserved_keys | disk_keys

    nfc_name = normalize_nfc(filename)
    parsed = Path(nfc_name)
    stem = parsed.stem
    suffix = parsed.suffix.lower()

    candidate = resolved_dir / f"{stem}{suffix}"
    cand_key = normalize_nfc_casefold(str(candidate))
    if cand_key not in all_taken:
        reserved_keys.add(cand_key)
        return candidate

    prefix6 = sha256[:6].lower()
    hashed = resolved_dir / f"{stem}__{prefix6}{suffix}"
    hashed_key = normalize_nfc_casefold(str(hashed))
    if hashed_key not in all_taken:
        reserved_keys.add(hashed_key)
        return hashed

    counter = 1
    while True:
        numbered = resolved_dir / f"{stem}__{prefix6}_{counter:02d}{suffix}"
        numbered_key = normalize_nfc_casefold(str(numbered))
        if numbered_key not in all_taken:
            reserved_keys.add(numbered_key)
            return numbered
        counter += 1
