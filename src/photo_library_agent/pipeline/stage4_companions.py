"""Stage 4 Companion Extraction (Live Photo .mov, RAW+JPEG/HEIC, DEC-045 Inheritance)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    ArchiveItemRecord,
    MediaType,
    PlanMode,
    PlannedAction,
    StagingJournalRecord,
    normalize_nfc_casefold,
)
from photo_library_agent.pipeline.naming import is_safe_regular_file
from photo_library_agent.pipeline.stage1_hygiene import (
    PipelineCandidate,
    StagingDestinationAllocator,
    extract_duration_seconds,
    get_tag,
)
from photo_library_agent.pipeline.stage2_dedup import quarantine_existing_needs_date_row
from photo_library_agent.pipeline.stage5_dates import (
    TIER1_ANOMALIES,
    extract_candidate_date,
    parse_exif_datetime,
)
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.magic_bytes import RAW_EXTS
from photo_library_agent.tools.media_decoder import int64_to_uint64

STILL_COMPANION_EXTS = frozenset({".jpg", ".jpeg", ".heic", ".heif"})


def _phash_similarity(ph1_i64: int, ph2_i64: int) -> float:
    u1 = int64_to_uint64(ph1_i64)
    u2 = int64_to_uint64(ph2_i64)
    return 1.0 - (int((u1 ^ u2).bit_count()) / 64.0)


def _aspect_ratio_exceeds_tolerance(
    w1: int | None, h1: int | None, w2: int | None, h2: int | None
) -> bool:
    if not (w1 and h1 and w2 and h2 and min(w1, h1) > 0 and min(w2, h2) > 0):
        return False
    r1 = max(w1, h1) / min(w1, h1)
    r2 = max(w2, h2) / min(w2, h2)
    return abs(r1 - r2) / max(r1, r2) > 0.01


def _parse_iso_dt_key(raw_iso: str | None) -> tuple[bool, datetime] | None:
    if not raw_iso:
        return None
    try:
        dt = datetime.fromisoformat(raw_iso)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        from datetime import UTC

        return True, dt.astimezone(UTC)
    return False, dt


def _extract_raw_dto_comparison_key(
    cand: PipelineCandidate,
) -> tuple[datetime | None, datetime | None]:
    """Return (unshifted_naive_dt, utc_dt_or_none) for ExifTool DTO comparison."""
    raw_dto = parse_exif_datetime(
        get_tag(
            cand.tags, "ExifIFD:DateTimeOriginal", "IFD0:DateTimeOriginal", "EXIF:DateTimeOriginal"
        ),
        offset_hint=get_tag(cand.tags, "ExifIFD:OffsetTimeOriginal", "EXIF:OffsetTimeOriginal"),
    )
    if raw_dto is None or not raw_dto.is_valid or raw_dto.naive_dt is None:
        return None, None
    utc_dt: datetime | None = None
    if raw_dto.tz_offset is not None:
        from datetime import UTC, timezone

        utc_dt = raw_dto.naive_dt.replace(tzinfo=timezone(raw_dto.tz_offset)).astimezone(UTC)
    return raw_dto.naive_dt, utc_dt


def _dto_diff_within_1s(
    t1_naive: datetime | None,
    t1_utc: datetime | None,
    t2_naive: datetime | None,
    t2_utc: datetime | None,
) -> bool | None:
    """Return True if <=1s, False if >1s, None if either timestamp missing."""
    if t1_naive is None or t2_naive is None:
        return None
    if t1_utc is not None and t2_utc is not None:
        return abs((t1_utc - t2_utc).total_seconds()) <= 1.0
    return abs((t1_naive - t2_naive).total_seconds()) <= 1.0


def pairs_have_conflict(still: PipelineCandidate, raw: PipelineCandidate) -> bool:
    """Return True if still and RAW violate Make/Model, DTO (> 1s), or > 1% aspect ratio guards."""
    if (
        still.exif_make
        and raw.exif_make
        and still.exif_make.strip().casefold() != raw.exif_make.strip().casefold()
    ):
        return True
    if (
        still.exif_model
        and raw.exif_model
        and still.exif_model.strip().casefold() != raw.exif_model.strip().casefold()
    ):
        return True

    s_naive, s_utc = _extract_raw_dto_comparison_key(still)
    r_naive, r_utc = _extract_raw_dto_comparison_key(raw)
    dto_ok = _dto_diff_within_1s(s_naive, s_utc, r_naive, r_utc)
    if dto_ok is False:
        return True

    return bool(_aspect_ratio_exceeds_tolerance(still.width, still.height, raw.width, raw.height))


def cross_folder_raw_still_match(
    still: PipelineCandidate,
    raw: PipelineCandidate,
    *,
    variant_similarity_threshold: float,
) -> bool:
    """Return True if cross-folder still & RAW pass Make+Model, DTO<=1s, ratio, and pHash."""
    if still.perceptual_hash is None or raw.perceptual_hash is None:
        return False
    if not (still.exif_make and raw.exif_make and still.exif_model and raw.exif_model):
        return False
    if still.exif_make.strip().casefold() != raw.exif_make.strip().casefold():
        return False
    if still.exif_model.strip().casefold() != raw.exif_model.strip().casefold():
        return False

    s_naive, s_utc = _extract_raw_dto_comparison_key(still)
    r_naive, r_utc = _extract_raw_dto_comparison_key(raw)
    if _dto_diff_within_1s(s_naive, s_utc, r_naive, r_utc) is not True:
        return False

    if _aspect_ratio_exceeds_tolerance(still.width, still.height, raw.width, raw.height):
        return False

    return (
        _phash_similarity(still.perceptual_hash, raw.perceptual_hash)
        >= variant_similarity_threshold
    )


def _archive_still_matches_raw(
    archive_still: ArchiveItemRecord,
    raw: PipelineCandidate,
    *,
    variant_similarity_threshold: float,
) -> bool:
    """Return True if read-only archived JPEG/HEIC/HEIF pairs with active RAW."""
    if archive_still.is_unreadable or archive_still.format_ext not in STILL_COMPANION_EXTS:
        return False
    if archive_still.perceptual_hash is None or raw.perceptual_hash is None:
        return False
    if not (
        archive_still.exif_make and archive_still.exif_model and raw.exif_make and raw.exif_model
    ):
        return False
    if archive_still.exif_make.strip().casefold() != raw.exif_make.strip().casefold():
        return False
    if archive_still.exif_model.strip().casefold() != raw.exif_model.strip().casefold():
        return False

    r_naive, r_utc = _extract_raw_dto_comparison_key(raw)
    if r_naive is None:
        return False

    arc_naive: datetime | None = None
    arc_utc: datetime | None = None
    if archive_still.original_exif_date:
        orig = parse_exif_datetime(archive_still.original_exif_date)
        if orig and orig.is_valid and orig.naive_dt is not None:
            arc_naive = orig.naive_dt
            if orig.tz_offset is not None:
                from datetime import UTC, timezone

                arc_utc = orig.naive_dt.replace(tzinfo=timezone(orig.tz_offset)).astimezone(UTC)
    if arc_naive is None and archive_still.resolved_timestamp:
        try:
            iso_dt = datetime.fromisoformat(archive_still.resolved_timestamp)
        except ValueError:
            iso_dt = None
        if iso_dt is not None:
            arc_naive = iso_dt.replace(tzinfo=None)
            if iso_dt.tzinfo is not None:
                from datetime import UTC

                arc_utc = iso_dt.astimezone(UTC)

    if _dto_diff_within_1s(arc_naive, arc_utc, r_naive, r_utc) is not True:
        return False

    if _aspect_ratio_exceeds_tolerance(
        archive_still.width, archive_still.height, raw.width, raw.height
    ):
        return False

    return (
        _phash_similarity(archive_still.perceptual_hash, raw.perceptual_hash)
        >= variant_similarity_threshold
    )


def _view_from_needs_date_row(
    row: StagingJournalRecord,
    tags: dict[str, object],
    *,
    xmp_tags: dict[str, object] | None = None,
) -> PipelineCandidate:
    cur = Path(row.current_path)
    ext = cur.suffix.lower()
    mtype: MediaType = (
        "video" if ext in {".mov", ".mp4", ".m4v", ".3gp", ".avi", ".mpg", ".mpeg"} else "photo"
    )
    cand = PipelineCandidate(
        item_id=row.item_id,
        scope="needs_date",
        source_path=Path(row.source_path),
        current_path=cur,
        original_inbox_folder=row.original_inbox_folder or ".",
        file_size=row.file_size,
        mtime_ns=0,
        media_type=mtype,
        format_ext=ext,
        original_sha256=row.original_sha256,
        xmp_source_path=Path(row.xmp_source_path) if row.xmp_source_path else None,
        xmp_sha256=row.original_xmp_sha256,
        pixel_hash=row.pixel_hash,
        perceptual_hash=row.perceptual_hash,
        width=row.width,
        height=row.height,
        needs_date_batch_id=row.needs_date_batch_id,
        raw_journal_row=row,
    )
    cand.populate_exif_fields(tags)
    if xmp_tags:
        cand.xmp_tags = dict(xmp_tags)
    return cand


def run_stage4_companions(
    candidates: list[PipelineCandidate],
    archive_items: Sequence[ArchiveItemRecord],
    remaining_needs_date_rows: Sequence[StagingJournalRecord],
    config: RuntimeConfig,
    exiftool: ExifToolBatchAdapter,
    allocator: StagingDestinationAllocator,
    review_actions: list[PlannedAction],
    referenced_needs_date_paths: list[Path],
    quarantined_needs_date_ids: set[str],
    *,
    mode: PlanMode,
    batch_tz: str | None,
    variant_similarity_threshold: float = 0.90,
    now_utc: datetime | None = None,
) -> list[PipelineCandidate]:
    """Quarantine Live .mov and paired RAWs -> _review/variants/; apply DEC-045 inheritance."""
    quarantined_ids: set[str] = set()
    quarantine_reasons: dict[str, str] = {}

    active_still_cids: dict[str, list[PipelineCandidate]] = defaultdict(list)
    for cand in candidates:
        if cand.format_ext in STILL_COMPANION_EXTS and cand.content_identifier:
            active_still_cids[cand.content_identifier].append(cand)

    archive_still_cids = {
        row.content_identifier
        for row in archive_items
        if row.media_type == "photo"
        and row.format_ext in STILL_COMPANION_EXTS
        and row.content_identifier
    }

    nd_still_by_cid: dict[str, list[StagingJournalRecord]] = defaultdict(list)
    nd_mov_by_cid: dict[str, list[StagingJournalRecord]] = defaultdict(list)
    nd_by_folder_stem: dict[tuple[str, str], list[StagingJournalRecord]] = defaultdict(list)

    if mode == "INBOX":
        for row in remaining_needs_date_rows:
            if row.item_id in quarantined_needs_date_ids:
                continue
            ext = Path(row.current_path).suffix.lower()
            if row.content_identifier:
                if ext in STILL_COMPANION_EXTS:
                    nd_still_by_cid[row.content_identifier].append(row)
                elif ext == ".mov":
                    nd_mov_by_cid[row.content_identifier].append(row)
            if row.original_inbox_folder and (ext in STILL_COMPANION_EXTS or ext in RAW_EXTS):
                key = (
                    normalize_nfc_casefold(row.original_inbox_folder),
                    normalize_nfc_casefold(Path(row.source_path).stem),
                )
                nd_by_folder_stem[key].append(row)

    # 1. Live Photo .mov matching (active batch, archive_items, and INBOX-mode _needs_date)
    for cand in candidates:
        if (
            cand.media_type == "video"
            and cand.format_ext == ".mov"
            and cand.duration_sec is not None
            and cand.duration_sec <= 5.0
            and cand.content_identifier
        ):
            cid = cand.content_identifier
            matched = bool(active_still_cids.get(cid)) or (cid in archive_still_cids)
            if not matched and mode == "INBOX" and cid in nd_still_by_cid:
                for nd_still in nd_still_by_cid[cid]:
                    referenced_needs_date_paths.append(Path(nd_still.current_path))
                    if nd_still.xmp_source_path:
                        referenced_needs_date_paths.append(Path(nd_still.xmp_source_path))
                matched = True
            if matched:
                quarantined_ids.add(cand.item_id)
                quarantine_reasons[cand.item_id] = "live_photo_motion"

    # In INBOX mode: active still matching existing _needs_date Live .mov
    if mode == "INBOX" and active_still_cids:
        nd_mov_check = [
            row
            for cid in active_still_cids
            for row in nd_mov_by_cid.get(cid, [])
            if row.item_id not in quarantined_needs_date_ids
            and is_safe_regular_file(Path(row.current_path), config.needs_date_dir)
        ]
        if nd_mov_check:
            m_tags, m_errs = exiftool.read_tags_batch([Path(r.current_path) for r in nd_mov_check])
            for row in nd_mov_check:
                rp = Path(row.current_path)
                if rp in m_errs or rp not in m_tags:
                    continue
                dur = extract_duration_seconds(m_tags[rp])
                if dur is not None and dur <= 5.0:
                    quarantined_needs_date_ids.add(row.item_id)
                    quarantine_existing_needs_date_row(
                        row,
                        config,
                        allocator,
                        review_actions,
                        referenced_needs_date_paths,
                        bucket="variants",
                        reason="live_photo_motion",
                    )

    # 2. RAW + JPEG/HEIC/HEIF pairing + DEC-045 date inheritance
    active_by_folder_stem: dict[tuple[str, str], list[PipelineCandidate]] = defaultdict(list)
    for cand in candidates:
        if cand.item_id in quarantined_ids:
            continue
        if cand.format_ext in STILL_COMPANION_EXTS or cand.format_ext in RAW_EXTS:
            key = (
                normalize_nfc_casefold(cand.original_inbox_folder),
                normalize_nfc_casefold(cand.source_path.stem),
            )
            active_by_folder_stem[key].append(cand)

    # Load ExifTool tags only for relevant _needs_date companions in INBOX mode
    nd_view_cache: dict[str, PipelineCandidate] = {}
    if mode == "INBOX" and active_by_folder_stem:
        needed_nd_rows: list[StagingJournalRecord] = []
        seen_nd: set[str] = set()
        for key in active_by_folder_stem:
            for row in nd_by_folder_stem.get(key, []):
                if (
                    row.item_id not in seen_nd
                    and row.item_id not in quarantined_needs_date_ids
                    and is_safe_regular_file(Path(row.current_path), config.needs_date_dir)
                ):
                    seen_nd.add(row.item_id)
                    needed_nd_rows.append(row)
        if needed_nd_rows:
            media_paths = [Path(r.current_path) for r in needed_nd_rows]
            xmp_paths = [
                Path(r.xmp_source_path)
                for r in needed_nd_rows
                if r.xmp_source_path
                and is_safe_regular_file(Path(r.xmp_source_path), config.needs_date_dir)
            ]
            ntags, nerrs = exiftool.read_tags_batch(media_paths + xmp_paths)
            for row in needed_nd_rows:
                rp = Path(row.current_path)
                if rp in nerrs or rp not in ntags:
                    continue
                xp = Path(row.xmp_source_path) if row.xmp_source_path else None
                row_xmp_tags: dict[str, object] = {}
                if xp is not None and xp not in nerrs and xp in ntags:
                    row_xmp_tags = dict(ntags[xp])
                nd_view_cache[row.item_id] = _view_from_needs_date_row(
                    row, dict(ntags[rp]), xmp_tags=row_xmp_tags
                )

    for key, group in active_by_folder_stem.items():
        stills = [c for c in group if c.format_ext in STILL_COMPANION_EXTS]
        raws = [c for c in group if c.format_ext in RAW_EXTS]

        # Match within active batch first
        for still in stills:
            for raw in raws:
                if raw.item_id in quarantined_ids:
                    continue
                if mode == "NEEDS_DATE_REENTRY" and (
                    still.needs_date_batch_id != raw.needs_date_batch_id
                ):
                    continue
                if pairs_have_conflict(still, raw):
                    continue
                _apply_dec045_inheritance(still, raw, batch_tz=batch_tz, now_utc=now_utc)
                quarantined_ids.add(raw.item_id)
                quarantine_reasons[raw.item_id] = "paired_raw"

        # Match _inbox <-> _needs_date in INBOX mode only (DEC-053)
        if mode == "INBOX" and key in nd_by_folder_stem:
            nd_items = [
                nd_view_cache[r.item_id]
                for r in nd_by_folder_stem[key]
                if r.item_id in nd_view_cache and r.item_id not in quarantined_needs_date_ids
            ]
            nd_raws = [v for v in nd_items if v.format_ext in RAW_EXTS]
            nd_stills = [v for v in nd_items if v.format_ext in STILL_COMPANION_EXTS]

            for still in stills:
                for nd_raw in nd_raws:
                    if nd_raw.item_id in quarantined_needs_date_ids:
                        continue
                    if pairs_have_conflict(still, nd_raw):
                        continue
                    _apply_dec045_inheritance(still, nd_raw, batch_tz=batch_tz, now_utc=now_utc)
                    quarantined_needs_date_ids.add(nd_raw.item_id)
                    assert nd_raw.raw_journal_row is not None
                    quarantine_existing_needs_date_row(
                        nd_raw.raw_journal_row,
                        config,
                        allocator,
                        review_actions,
                        referenced_needs_date_paths,
                        bucket="variants",
                        reason="paired_raw",
                    )

            for raw in raws:
                if raw.item_id in quarantined_ids:
                    continue
                for nd_still_cand in nd_stills:
                    if pairs_have_conflict(nd_still_cand, raw):
                        continue
                    referenced_needs_date_paths.append(nd_still_cand.current_path)
                    if nd_still_cand.xmp_source_path:
                        referenced_needs_date_paths.append(nd_still_cand.xmp_source_path)
                    quarantined_ids.add(raw.item_id)
                    quarantine_reasons[raw.item_id] = "paired_raw_matching_needs_date_still"
                    break

    # 3. M1.2 Cross-folder & <ARCHIVE_ROOT> RAW + JPEG/HEIC/HEIF matching (DEC-035/051 exempt)
    remaining_stills = [
        c
        for c in candidates
        if c.item_id not in quarantined_ids and c.format_ext in STILL_COMPANION_EXTS
    ]
    remaining_raws = [
        c for c in candidates if c.item_id not in quarantined_ids and c.format_ext in RAW_EXTS
    ]

    for still in remaining_stills:
        for raw in remaining_raws:
            if raw.item_id in quarantined_ids:
                continue
            if mode == "NEEDS_DATE_REENTRY" and (
                still.needs_date_batch_id != raw.needs_date_batch_id
            ):
                continue
            if cross_folder_raw_still_match(
                still, raw, variant_similarity_threshold=variant_similarity_threshold
            ):
                _apply_dec045_inheritance(still, raw, batch_tz=batch_tz, now_utc=now_utc)
                quarantined_ids.add(raw.item_id)
                quarantine_reasons[raw.item_id] = "paired_raw_cross_folder"

    # Match surviving active RAWs against indexed <ARCHIVE_ROOT> stills (never inverse DEC-051!)
    remaining_raws_after_batch = [r for r in remaining_raws if r.item_id not in quarantined_ids]
    if remaining_raws_after_batch:
        arc_stills_by_camera: dict[tuple[str, str], list[ArchiveItemRecord]] = defaultdict(list)
        for arc_row in archive_items:
            if (
                not arc_row.is_unreadable
                and arc_row.media_type == "photo"
                and arc_row.format_ext in STILL_COMPANION_EXTS
                and arc_row.perceptual_hash is not None
                and arc_row.exif_make
                and arc_row.exif_model
            ):
                arc_stills_by_camera[
                    (arc_row.exif_make.strip().casefold(), arc_row.exif_model.strip().casefold())
                ].append(arc_row)

        for raw in remaining_raws_after_batch:
            if raw.perceptual_hash is None or not raw.exif_make or not raw.exif_model:
                continue
            cam_key = (raw.exif_make.strip().casefold(), raw.exif_model.strip().casefold())
            for arc_still in arc_stills_by_camera.get(cam_key, ()):
                if _archive_still_matches_raw(
                    arc_still, raw, variant_similarity_threshold=variant_similarity_threshold
                ):
                    quarantined_ids.add(raw.item_id)
                    quarantine_reasons[raw.item_id] = "paired_raw_archive_still"
                    break

    # Cross-folder matching with _needs_date/ in INBOX mode (DEC-053)
    remaining_raws_final = [r for r in remaining_raws if r.item_id not in quarantined_ids]
    if mode == "INBOX" and (remaining_stills or remaining_raws_final):
        cross_nd_rows = [
            row
            for row in remaining_needs_date_rows
            if row.item_id not in quarantined_needs_date_ids
            and row.perceptual_hash is not None
            and row.exif_make
            and row.exif_model
            and Path(row.current_path).suffix.lower() in (STILL_COMPANION_EXTS | RAW_EXTS)
            and is_safe_regular_file(Path(row.current_path), config.needs_date_dir)
        ]
        # Filter down to rows matching active still/raw camera makes/models before calling ExifTool
        active_cameras = {
            (c.exif_make.strip().casefold(), c.exif_model.strip().casefold())
            for c in (*remaining_stills, *remaining_raws_final)
            if c.perceptual_hash is not None and c.exif_make and c.exif_model
        }
        candidate_nd_rows = [
            row
            for row in cross_nd_rows
            if (row.exif_make or "").strip().casefold()
            and (row.exif_model or "").strip().casefold()
            and (
                (row.exif_make or "").strip().casefold(),
                (row.exif_model or "").strip().casefold(),
            )
            in active_cameras
        ]
        need_fetch = [row for row in candidate_nd_rows if row.item_id not in nd_view_cache]
        if need_fetch:
            c_media = [Path(r.current_path) for r in need_fetch]
            c_xmp = [
                Path(r.xmp_source_path)
                for r in need_fetch
                if r.xmp_source_path
                and is_safe_regular_file(Path(r.xmp_source_path), config.needs_date_dir)
            ]
            c_tags, c_errs = exiftool.read_tags_batch(c_media + c_xmp)
            for row in need_fetch:
                rp = Path(row.current_path)
                if rp in c_errs or rp not in c_tags:
                    continue
                xp = Path(row.xmp_source_path) if row.xmp_source_path else None
                rx_tags = (
                    dict(c_tags[xp])
                    if (xp is not None and xp not in c_errs and xp in c_tags)
                    else {}
                )
                nd_view_cache[row.item_id] = _view_from_needs_date_row(
                    row, dict(c_tags[rp]), xmp_tags=rx_tags
                )

        nd_cross_raws = [
            nd_view_cache[r.item_id]
            for r in candidate_nd_rows
            if r.item_id in nd_view_cache
            and r.item_id not in quarantined_needs_date_ids
            and Path(r.current_path).suffix.lower() in RAW_EXTS
        ]
        nd_cross_stills = [
            nd_view_cache[r.item_id]
            for r in candidate_nd_rows
            if r.item_id in nd_view_cache
            and r.item_id not in quarantined_needs_date_ids
            and Path(r.current_path).suffix.lower() in STILL_COMPANION_EXTS
        ]
        for still in remaining_stills:
            for nd_raw in nd_cross_raws:
                if nd_raw.item_id in quarantined_needs_date_ids:
                    continue
                if cross_folder_raw_still_match(
                    still, nd_raw, variant_similarity_threshold=variant_similarity_threshold
                ):
                    _apply_dec045_inheritance(still, nd_raw, batch_tz=batch_tz, now_utc=now_utc)
                    quarantined_needs_date_ids.add(nd_raw.item_id)
                    assert nd_raw.raw_journal_row is not None
                    quarantine_existing_needs_date_row(
                        nd_raw.raw_journal_row,
                        config,
                        allocator,
                        review_actions,
                        referenced_needs_date_paths,
                        bucket="variants",
                        reason="paired_raw_cross_folder",
                    )

        for raw in remaining_raws_final:
            if raw.item_id in quarantined_ids:
                continue
            for nd_still_cand in nd_cross_stills:
                if cross_folder_raw_still_match(
                    nd_still_cand, raw, variant_similarity_threshold=variant_similarity_threshold
                ):
                    referenced_needs_date_paths.append(nd_still_cand.current_path)
                    if nd_still_cand.xmp_source_path:
                        referenced_needs_date_paths.append(nd_still_cand.xmp_source_path)
                    quarantined_ids.add(raw.item_id)
                    quarantine_reasons[raw.item_id] = "paired_raw_matching_needs_date_still"
                    break

    survivors: list[PipelineCandidate] = []
    for cand in candidates:
        if cand.item_id in quarantined_ids:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand, "variants", quarantine_reasons[cand.item_id]
                )
            )
        else:
            survivors.append(cand)
    return survivors


def _apply_dec045_inheritance(
    still: PipelineCandidate,
    raw: PipelineCandidate,
    *,
    batch_tz: str | None,
    now_utc: datetime | None,
) -> None:
    """Apply DEC-045 date inheritance when still has missing/zero date and paired RAW is valid."""
    if still.date_source in {
        "inherited_raw",
        "manual_exact",
        "manual_mtime",
        "manual_approx",
        "manual_shift",
        "manual_tz",
    }:
        return
    still_ext = extract_candidate_date(still, batch_tz=batch_tz, now_utc=now_utc)
    if (
        "missing_date" not in still_ext.anomaly_reasons
        and "zero_date" not in still_ext.anomaly_reasons
    ):
        return
    # Also preserves valid filename_parsed stills (where missing_date/zero_date are absent).

    raw_ext = extract_candidate_date(raw, batch_tz=batch_tz, now_utc=now_utc)
    if raw_ext.resolved_local is None:
        return
    if any(r in TIER1_ANOMALIES for r in raw_ext.anomaly_reasons):
        return
    # Must come from RAW's own capture metadata (not unverified filename fallback if RAW lacks EXIF)
    if raw_ext.date_source not in {"internal_exif", "internal_xmp", "sidecar_xmp"}:
        return

    still.resolved_timestamp = raw_ext.resolved_local.isoformat()
    still.original_exif_date = raw_ext.original_exif_date
    still.date_precision = "exact"
    still.date_source = "inherited_raw"
    still.target_tz = raw_ext.target_tz
    still.requires_staged_write = True
