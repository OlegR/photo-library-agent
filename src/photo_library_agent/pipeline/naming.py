"""Canonical archive naming, Ukrainian months, NFC helpers, approx synthesis & collisions."""

from __future__ import annotations

import gc
import os
import re
import stat
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from photo_library_agent.config import RuntimeConfig, parse_timezone_spec
from photo_library_agent.contracts import (
    ApproxBucket,
    ArchiveItemRecord,
    PlannedAction,
    PlanWarning,
    normalize_nfc,
    normalize_nfc_casefold,
)
from photo_library_agent.db.store import LibraryDB
from photo_library_agent.errors import VolumeIOError
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.magic_bytes import (
    PHOTO_SELF_CONTAINED_EXTS,
    RAW_EXTS,
    VIDEO_LEGACY_EXTS,
    VIDEO_SELF_CONTAINED_EXTS,
)
from photo_library_agent.tools.media_decoder import (
    MAX_VLM_DEFAULT_EDGE_PX,
    CorruptedImageError,
    encode_image_for_vlm,
    encode_jpeg_bytes_for_vlm,
)
from photo_library_agent.tools.video_adapter import VideoAdapter, VideoAdapterError
from photo_library_agent.tools.vlm_provider import (
    LocalModelProvider,
    VlmDayBucket,
    VLMProviderError,
)

if TYPE_CHECKING:
    from photo_library_agent.pipeline.stage1_hygiene import (
        PipelineCandidate,
        StagingDestinationAllocator,
    )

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

_TRAILING_INT_RE = re.compile(r"(\d+)$")
_COUNTER_STEM_MONTH_RE = re.compile(r"^(\d{4})-(\d{2}) \((\d{4,})\)(?:_\d{2,})?$")
_COUNTER_STEM_YEAR_RE = re.compile(r"^(\d{4}) \((\d{4,})\)(?:_\d{2,})?$")
_NATURAL_SPLIT_RE = re.compile(r"(\d+)")

_DAY_BUCKET_BOUNDS: dict[str, tuple[int, int]] = {
    "m1_default": (13 * 3600, 23 * 3600 + 59 * 60 + 59),
    "morning": (9 * 3600, 12 * 3600 + 59 * 60 + 59),
    "midday": (13 * 3600, 17 * 3600 + 59 * 60 + 59),
    "sunset": (18 * 3600, 19 * 3600 + 59 * 60 + 59),
    "evening": (20 * 3600, 21 * 3600 + 59 * 60 + 59),
    "night": (22 * 3600, 23 * 3600 + 59 * 60 + 59),
}

_DAY_BUCKET_ORDER: dict[str, int] = {
    "morning": 0,
    "midday": 1,
    "m1_default": 1,
    "sunset": 2,
    "evening": 3,
    "night": 4,
}


def is_within_dir(path: Path, root: Path) -> bool:
    """Return True if resolved path resides strictly inside resolved root."""
    return path.resolve(strict=False).is_relative_to(root.resolve(strict=False))


def is_safe_regular_file(path: Path, root: Path) -> bool:
    """Return True if path resolves within root and is a non-symlink regular file."""
    if not is_within_dir(path, root):
        return False
    try:
        lst = path.lstat()
    except OSError:
        return False
    return not stat.S_ISLNK(lst.st_mode) and stat.S_ISREG(lst.st_mode)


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


def _natural_key(name: str) -> tuple[tuple[int, int | str], ...]:
    parts = _NATURAL_SPLIT_RE.split(normalize_nfc_casefold(name))
    out: list[tuple[int, int | str]] = []
    for part in parts:
        if not part:
            continue
        if part.isdigit():
            out.append((0, int(part)))
        else:
            out.append((1, part))
    return tuple(out)


def _approx_sort_key(
    cand: PipelineCandidate,
) -> tuple[int, int, int, int, str, int, tuple[tuple[int, int | str], ...]]:
    """Approx sort chain: VLM daytime bucket -> M1.1 trailing_int -> orig_exif -> mtime -> name."""
    bucket_rank = _DAY_BUCKET_ORDER.get(cand.approx_bucket or "", 1)
    stem = cand.source_path.stem
    m = _TRAILING_INT_RE.search(stem)
    if m:
        has_int_rank = 0
        trailing_val = int(m.group(1))
    else:
        has_int_rank = 1
        trailing_val = 0

    if cand.original_exif_date:
        from photo_library_agent.pipeline.stage5_dates import parse_exif_datetime

        exif_rank = 0
        parsed = parse_exif_datetime(cand.original_exif_date)
        if parsed and parsed.is_valid and parsed.naive_dt is not None:
            if parsed.tz_offset is not None:
                exif_key = parsed.to_utc(UTC).strftime("%Y-%m-%dT%H:%M:%S")
            else:
                exif_key = parsed.naive_dt.strftime("%Y-%m-%dT%H:%M:%S")
        else:
            exif_key = cand.original_exif_date
    else:
        exif_rank = 1
        exif_key = ""

    return (
        bucket_rank,
        has_int_rank,
        trailing_val,
        exif_rank,
        exif_key,
        cand.mtime_ns,
        _natural_key(cand.source_path.name),
    )


def _classify_video_day_bucket(
    cand: PipelineCandidate,
    *,
    video_adapter: VideoAdapter,
    vlm_provider: LocalModelProvider,
    warnings: list[PlanWarning],
) -> ApproxBucket:
    try:
        frames = video_adapter.extract_keyframes(cand.current_path, max_frames=3)
    except VideoAdapterError as exc:
        warnings.append(
            PlanWarning(
                code="vlm_video_approx_fallback",
                message=f"Video keyframe extraction failed; defaulting to midday: {exc}",
                path=str(cand.current_path),
            )
        )
        return "midday"

    votes: list[VlmDayBucket] = []
    for kf in frames:
        try:
            b64 = encode_jpeg_bytes_for_vlm(
                kf.jpeg_bytes,
                source_label=f"{cand.current_path.name}@{kf.timestamp_sec:.1f}s",
                max_edge_px=MAX_VLM_DEFAULT_EDGE_PX,
            )
            verdict = vlm_provider.classify_day_bucket(b64, filename=cand.source_path.name)
            votes.append(verdict.bucket)
        except (CorruptedImageError, VLMProviderError) as exc:
            warnings.append(
                PlanWarning(
                    code="vlm_video_frame_approx_fallback",
                    message=f"Video keyframe VLM classification error; ignored frame: {exc}",
                    path=str(cand.current_path),
                )
            )
            continue

    if not votes:
        return "midday"
    counts = Counter(votes)
    winner = min(counts.keys(), key=lambda b: (-counts[b], _DAY_BUCKET_ORDER.get(b, 1)))
    return winner


def _populate_vlm_approx_buckets(
    archive_candidates: Sequence[PipelineCandidate],
    *,
    exiftool: ExifToolBatchAdapter | None,
    vlm_provider: LocalModelProvider,
    warnings: list[PlanWarning],
) -> None:
    targets = [
        c
        for c in archive_candidates
        if (c.date_precision or "exact") in {"day_approx", "month_approx", "year_approx"}
        and c.approx_bucket in {None, "m1_default"}
    ]
    if not targets:
        return

    gc.collect()
    video_adapter: VideoAdapter | None = None
    for cand in targets:
        if cand.media_type == "video":
            if video_adapter is None:
                video_adapter = VideoAdapter()
            cand.approx_bucket = _classify_video_day_bucket(
                cand,
                video_adapter=video_adapter,
                vlm_provider=vlm_provider,
                warnings=warnings,
            )
            continue

        try:
            encoded = encode_image_for_vlm(
                cand.current_path,
                is_raw=(cand.format_ext in RAW_EXTS),
                exiftool=exiftool,
                max_edge_px=MAX_VLM_DEFAULT_EDGE_PX,
            )
        except VolumeIOError:
            raise
        except CorruptedImageError as exc:
            warnings.append(
                PlanWarning(
                    code="vlm_approx_corrupt_fallback",
                    message=f"Image decode error during VLM approx; defaulting to midday: {exc}",
                    path=str(cand.current_path),
                )
            )
            cand.approx_bucket = "midday"
            continue

        if encoded is None:
            cand.approx_bucket = "midday"
            continue

        try:
            verdict = vlm_provider.classify_day_bucket(encoded, filename=cand.source_path.name)
            cand.approx_bucket = verdict.bucket
        except VLMProviderError as exc:
            warnings.append(
                PlanWarning(
                    code="vlm_approx_bucket_fallback",
                    message=f"VLM daytime bucket classification fallback to midday: {exc}",
                    path=str(cand.current_path),
                )
            )
            cand.approx_bucket = "midday"


def _day_seconds(dt: datetime) -> int:
    return dt.hour * 3600 + dt.minute * 60 + dt.second


def _seconds_to_time(sec: int) -> time:
    h = sec // 3600
    rem = sec % 3600
    return time(h, rem // 60, rem % 60)


def _allocate_day_approx_seconds(
    count: int,
    bucket_start: int,
    bucket_end: int,
    occupied: set[int],
    max_existing_bucket_sec: int | None,
) -> list[int]:
    """Allocate day_approx seconds per DEC-022 / domain_rules §4.4."""

    def _try_step(step: int) -> list[int] | None:
        cur = (
            max(bucket_start, max_existing_bucket_sec + step)
            if max_existing_bucket_sec is not None
            else bucket_start
        )
        allocated: list[int] = []
        for _ in range(count):
            while cur <= bucket_end and cur in occupied:
                cur += 1
            if cur > bucket_end:
                return None
            allocated.append(cur)
            cur += step
        return allocated

    for step in (10, 1):
        fit = _try_step(step)
        if fit is not None:
            for s in fit:
                occupied.add(s)
            return fit

    # Fallback tail exhaustion: pack remaining unoccupied slots in [bucket_start, bucket_end] at +1s
    free_slots = [s for s in range(bucket_start, bucket_end + 1) if s not in occupied]
    assigned: list[int] = []
    for _ in range(count):
        if free_slots:
            slot = free_slots.pop(0)
            occupied.add(slot)
            assigned.append(slot)
        else:
            occupied.add(bucket_end)
            assigned.append(bucket_end)
    return assigned


def _advance_cursor_step(prev_date: date, prev_time: time) -> tuple[date, time, bool]:
    if prev_time <= time(23, 59, 49):
        dt = datetime.combine(prev_date, prev_time) + timedelta(seconds=10)
        return dt.date(), dt.time(), False
    if prev_time < time(23, 59, 59):
        dt = datetime.combine(prev_date, prev_time) + timedelta(seconds=1)
        return dt.date(), dt.time(), False
    return prev_date + timedelta(days=1), time(9, 0, 0), True


def _resolve_archive_collision(
    folder: Path,
    base_stem: str,
    ext: str,
    will_archive_xmp: bool,
    reserved_archive_keys: set[str],
    archive_dir_cache: dict[Path, set[str]],
) -> tuple[Path, Path | None]:
    resolved_dir = folder.resolve(strict=False)
    if resolved_dir not in archive_dir_cache:
        archive_dir_cache[resolved_dir] = collect_existing_dir_keys(resolved_dir)
    existing_keys = archive_dir_cache[resolved_dir]

    def _pair_is_free(stem: str) -> tuple[bool, Path, Path | None]:
        media_p = resolved_dir / f"{stem}{ext}"
        m_key = normalize_nfc_casefold(str(media_p))
        if m_key in existing_keys or m_key in reserved_archive_keys:
            return False, media_p, None
        xmp_p: Path | None = None
        if will_archive_xmp:
            xmp_p = resolved_dir / f"{stem}{ext}.xmp"
            x_key = normalize_nfc_casefold(str(xmp_p))
            if x_key in existing_keys or x_key in reserved_archive_keys:
                return False, media_p, None
        return True, media_p, xmp_p

    ok, m_path, x_path = _pair_is_free(base_stem)
    if ok:
        reserved_archive_keys.add(normalize_nfc_casefold(str(m_path)))
        if x_path is not None:
            reserved_archive_keys.add(normalize_nfc_casefold(str(x_path)))
        return m_path, x_path

    suffix_num = 1
    while True:
        cand_stem = f"{base_stem}_{suffix_num:02d}"
        ok, m_path, x_path = _pair_is_free(cand_stem)
        if ok:
            reserved_archive_keys.add(normalize_nfc_casefold(str(m_path)))
            if x_path is not None:
                reserved_archive_keys.add(normalize_nfc_casefold(str(x_path)))
            return m_path, x_path
        suffix_num += 1


def _scanned_dir_max_counter(folder: Path, prefix_pattern: re.Pattern[str]) -> int:
    resolved = folder.resolve(strict=False)
    if not resolved.exists():
        return 0
    max_seq = 0
    allowed = PHOTO_SELF_CONTAINED_EXTS | RAW_EXTS | VIDEO_SELF_CONTAINED_EXTS | VIDEO_LEGACY_EXTS
    with os.scandir(resolved) as entries:
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            p = Path(normalize_nfc(entry.name))
            if p.suffix.lower() not in allowed:
                continue
            m = prefix_pattern.match(p.stem)
            if m:
                max_seq = max(max_seq, int(m.groups()[-1]))
    return max_seq


def _assign_counter_approx_group(
    *,
    label: str,
    folder_key: str,
    folder: Path,
    stem_re: re.Pattern[str],
    min_date: date,
    group: list[PipelineCandidate],
    db: LibraryDB,
    warnings: list[PlanWarning],
) -> None:
    """Assign counter sequence and monotonic timestamp floor >= min_date 09:00:00."""
    ordered = sorted(group, key=_approx_sort_key)
    cursor = db.get_folder_cursor(folder_key)
    scanned_seq = _scanned_dir_max_counter(folder, stem_re)
    max_seq = max(cursor.max_counter_seq if cursor else 0, scanned_seq)

    cur_date: date | None = date.fromisoformat(cursor.anchor_date) if cursor else None
    cur_time: time | None = time.fromisoformat(cursor.anchor_time) if cursor else None
    min_time = time(9, 0, 0)
    warned = False

    for offset, cand in enumerate(ordered, start=1):
        seq = max_seq + offset
        if cur_date is None or cur_time is None:
            cur_date, cur_time = min_date, min_time
        else:
            cur_date, cur_time, wrapped = _advance_cursor_step(cur_date, cur_time)
            if (cur_date, cur_time) < (min_date, min_time):
                cur_date, cur_time = min_date, min_time
            if wrapped and not warned:
                warned = True
                warnings.append(
                    PlanWarning(
                        code="folder_cursor_day_overflow",
                        message=(
                            f"{label} anchor overflowed 23:59:59 in {folder_key}; "
                            f"advanced to {cur_date.isoformat()} 09:00:00."
                        ),
                    )
                )
        tz = parse_timezone_spec(cand.target_tz)
        anchor_dt = datetime.combine(cur_date, cur_time, tzinfo=tz)
        cand.counter_seq = seq
        cand.resolved_timestamp = anchor_dt.isoformat()
        cand.requires_staged_write = True


def assign_archive_destinations_stage7b(
    archive_candidates: list[PipelineCandidate],
    archive_items: Sequence[ArchiveItemRecord],
    config: RuntimeConfig,
    db: LibraryDB,
    allocator: StagingDestinationAllocator,
    warnings: list[PlanWarning],
    *,
    exiftool: ExifToolBatchAdapter | None = None,
    vlm_provider: LocalModelProvider | None = None,
) -> list[PlannedAction]:
    """Execute Stage 7b final naming, M1.2 VLM approx allocation, and collision resolution."""
    if vlm_provider is not None:
        _populate_vlm_approx_buckets(
            archive_candidates,
            exiftool=exiftool,
            vlm_provider=vlm_provider,
            warnings=warnings,
        )

    archive_root = config.resolved_archive_root
    reserved_archive_keys: set[str] = {
        normalize_nfc_casefold(str(archive_root / row.path)) for row in archive_items
    }
    archive_dir_cache: dict[Path, set[str]] = {}

    # Seed occupied seconds & day_approx bucket watermarks per calendar date from archive_items
    occupied_by_day: dict[tuple[int, int, int], set[int]] = defaultdict(set)
    day_bucket_max_sec: dict[tuple[int, int, int, str], int] = {}
    for row in archive_items:
        if not row.resolved_timestamp:
            continue
        try:
            dt = datetime.fromisoformat(row.resolved_timestamp)
        except ValueError:
            continue
        dkey = (dt.year, dt.month, dt.day)
        sec = _day_seconds(dt)
        occupied_by_day[dkey].add(sec)
        if row.date_precision == "day_approx" and row.approx_bucket:
            bkey = (*dkey, row.approx_bucket)
            prev = day_bucket_max_sec.get(bkey)
            if prev is None or sec > prev:
                day_bucket_max_sec[bkey] = sec

    # Partition active archive candidates
    exact_cands: list[PipelineCandidate] = []
    day_approx_groups: dict[tuple[int, int, int, ApproxBucket], list[PipelineCandidate]] = (
        defaultdict(list)
    )
    month_approx_groups: dict[tuple[int, int], list[PipelineCandidate]] = defaultdict(list)
    year_approx_groups: dict[int, list[PipelineCandidate]] = defaultdict(list)

    for cand in archive_candidates:
        assert cand.resolved_timestamp is not None
        dt = datetime.fromisoformat(cand.resolved_timestamp)
        prec = cand.date_precision or "exact"
        if prec == "day_approx":
            bucket: ApproxBucket = cand.approx_bucket or "m1_default"
            day_approx_groups[(dt.year, dt.month, dt.day, bucket)].append(cand)
        elif prec == "month_approx":
            month_approx_groups[(dt.year, dt.month)].append(cand)
        elif prec == "year_approx":
            year_approx_groups[dt.year].append(cand)
        else:
            exact_cands.append(cand)
            occupied_by_day[(dt.year, dt.month, dt.day)].add(_day_seconds(dt))

    # Assign day_approx timestamps deterministically per day+bucket
    for (y, m, d, bucket), group in sorted(day_approx_groups.items()):
        ordered = sorted(group, key=_approx_sort_key)
        b_start, b_end = _DAY_BUCKET_BOUNDS[bucket]
        occ = occupied_by_day[(y, m, d)]
        max_existing = day_bucket_max_sec.get((y, m, d, bucket))
        allocated_secs = _allocate_day_approx_seconds(
            len(ordered), b_start, b_end, occ, max_existing
        )
        for cand, sec in zip(ordered, allocated_secs, strict=True):
            prev_dt = datetime.fromisoformat(cand.resolved_timestamp or "")
            tz = prev_dt.tzinfo or parse_timezone_spec(cand.target_tz)
            new_dt = datetime(y, m, d, 0, 0, 0, tzinfo=tz)
            t = _seconds_to_time(sec)
            new_dt = new_dt.replace(hour=t.hour, minute=t.minute, second=t.second)
            cand.resolved_timestamp = new_dt.isoformat()
            cand.approx_bucket = bucket
            cand.requires_staged_write = True
            day_bucket_max_sec[(y, m, d, bucket)] = max(
                day_bucket_max_sec.get((y, m, d, bucket), b_start), sec
            )

    # Assign month_approx counters & monotonic cursor anchors (DEC-027)
    for (y, m), group in sorted(month_approx_groups.items()):
        _assign_counter_approx_group(
            label="month_approx",
            folder_key=f"{y:04d}-{m:02d}",
            folder=archive_root / f"{y:04d}" / UKRAINIAN_MONTHS[m],
            stem_re=_COUNTER_STEM_MONTH_RE,
            min_date=date(y, m, 1),
            group=group,
            db=db,
            warnings=warnings,
        )

    # Assign year_approx counters & monotonic cursor anchors (DEC-027)
    for y, group in sorted(year_approx_groups.items()):
        _assign_counter_approx_group(
            label="year_approx",
            folder_key=f"{y:04d}",
            folder=archive_root / f"{y:04d}",
            stem_re=_COUNTER_STEM_YEAR_RE,
            min_date=date(y, 1, 1),
            group=group,
            db=db,
            warnings=warnings,
        )

    # Resolve canonical archive destinations + XMP dispositions in deterministic order
    actions: list[PlannedAction] = []
    for cand in archive_candidates:
        assert cand.resolved_timestamp is not None
        dt = datetime.fromisoformat(cand.resolved_timestamp)
        prec = cand.date_precision or "exact"

        if prec == "month_approx":
            assert cand.counter_seq is not None
            folder = archive_root / f"{dt.year:04d}" / UKRAINIAN_MONTHS[dt.month]
            base_stem = f"{dt.year:04d}-{dt.month:02d} ({cand.counter_seq:04d})"
        elif prec == "year_approx":
            assert cand.counter_seq is not None
            folder = archive_root / f"{dt.year:04d}"
            base_stem = f"{dt.year:04d} ({cand.counter_seq:04d})"
        else:
            folder = (
                archive_root
                / f"{dt.year:04d}"
                / UKRAINIAN_MONTHS[dt.month]
                / f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
            )
            base_stem = (
                f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d} "
                f"({dt.hour:02d}-{dt.minute:02d}-{dt.second:02d})"
            )

        is_non_mutated = cand.format_ext in RAW_EXTS or cand.format_ext in VIDEO_LEGACY_EXTS
        # Non-mutated media archive .xmp when incoming exists OR staged write creates it;
        # self-contained media discard incoming .xmp unless DEC-030 dynamic fallback triggers.
        archives_xmp = is_non_mutated and (
            cand.xmp_source_path is not None or cand.requires_staged_write
        )
        media_dst, archived_xmp_dst = _resolve_archive_collision(
            folder,
            base_stem,
            cand.format_ext,
            will_archive_xmp=archives_xmp,
            reserved_archive_keys=reserved_archive_keys,
            archive_dir_cache=archive_dir_cache,
        )

        final_xmp_target: Path | None = archived_xmp_dst
        if not is_non_mutated and cand.xmp_source_path is not None and cand.xmp_sha256 is not None:
            # DEC-040: discarded .xmp preserves its original filename in _review/unsupported/
            final_xmp_target = allocator.allocate_discarded_xmp(
                cand.xmp_source_path.name, cand.xmp_sha256
            )
        if (
            not is_non_mutated
            and cand.requires_staged_write
            and cand.format_ext in {".png", ".3gp"}
        ):
            warnings.append(
                PlanWarning(
                    code="dec030_potential_xmp_fallback",
                    message=(
                        f"Format {cand.format_ext} may trigger DEC-030 XMP sidecar fallback "
                        f"during Stage 8 write: {cand.current_path.name}"
                    ),
                    path=str(cand.current_path),
                )
            )

        cand.target_path = media_dst
        cand.xmp_target_path = final_xmp_target
        actions.append(
            PlannedAction(
                item_id=cand.item_id,
                item_type="MEDIA",
                source_path=str(cand.source_path),
                current_path=str(cand.current_path),
                target_path=str(media_dst),
                xmp_source_path=str(cand.xmp_source_path) if cand.xmp_source_path else None,
                xmp_target_path=str(final_xmp_target) if final_xmp_target else None,
                planned_action="ARCHIVE",
                needs_date_batch_id=cand.needs_date_batch_id,
                original_inbox_folder=cand.original_inbox_folder,
                anomaly_reasons=list(cand.anomaly_reasons),
                pre_1995_confirmed=cand.pre_1995_confirmed,
                richer_exif_for_phase2=cand.richer_exif_for_phase2,
                original_sha256=cand.original_sha256,
                original_xmp_sha256=cand.xmp_sha256,
                file_size=cand.file_size,
                pixel_hash=cand.pixel_hash,
                perceptual_hash=cand.perceptual_hash,
                width=cand.width,
                height=cand.height,
                exif_make=cand.exif_make,
                exif_model=cand.exif_model,
                exif_completeness_score=cand.exif_completeness_score,
                content_identifier=cand.content_identifier,
                original_exif_date=cand.original_exif_date,
                date_precision=cand.date_precision,
                date_source=cand.date_source,
                approx_bucket=cand.approx_bucket,
                resolved_timestamp=cand.resolved_timestamp,
                counter_seq=cand.counter_seq,
                requires_staged_write=cand.requires_staged_write,
                media_type=cand.media_type,
                format_ext=cand.format_ext,
                target_tz=cand.target_tz,
                reason="archive",
            )
        )

    return actions
