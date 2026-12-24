"""Stage 2 & Stage 5a Exact/Pixel Deduplication + EXIF Completeness Score (ADR-004)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    ArchiveItemRecord,
    PlannedAction,
    ProgressEvent,
    StagingJournalRecord,
    normalize_nfc_casefold,
)
from photo_library_agent.pipeline.stage1_hygiene import (
    PipelineCandidate,
    StagingDestinationAllocator,
    clean_tag_str,
    get_tag,
    parse_gps_pair,
)
from photo_library_agent.pipeline.stage5_dates import TIER1_ANOMALIES, extract_candidate_date
from photo_library_agent.tools.media_decoder import (
    DecodedImageInfo,
    decode_pixel_hashes_batch,
    is_pixel_hash_supported,
)


def compute_exif_completeness_score(
    tags: Mapping[str, object],
    *,
    has_valid_dto: bool,
    gps_coords: tuple[float, float] | None,
) -> int:
    """Compute EXIF Completeness Score (0..5) per TECH_SPEC §6.3."""
    score = 0
    if has_valid_dto:
        score += 1
    if clean_tag_str(
        get_tag(tags, "IFD0:Make", "EXIF:Make", "QuickTime:Make", "Keys:Make", "UserData:Make")
    ):
        score += 1
    if clean_tag_str(
        get_tag(tags, "IFD0:Model", "EXIF:Model", "QuickTime:Model", "Keys:Model", "UserData:Model")
    ):
        score += 1
    if gps_coords is not None or parse_gps_pair(tags) is not None:
        score += 1
    if clean_tag_str(
        get_tag(
            tags,
            "ExifIFD:LensModel",
            "EXIF:LensModel",
            "Composite:LensID",
            "XMP-aux:Lens",
            "XMP-exifEX:LensModel",
        )
    ):
        score += 1
    return score


def compute_pixel_hashes_and_exif_scores(
    candidates: list[PipelineCandidate],
    allocator: StagingDestinationAllocator,
    review_actions: list[PlannedAction],
    *,
    batch_tz: str | None,
    now_utc: datetime | None = None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> list[PipelineCandidate]:
    """Decode standard images for pixel_hash_v1 and compute EXIF scores cleanly."""
    need_hash_paths = [
        cand.current_path
        for cand in candidates
        if is_pixel_hash_supported(cand.format_ext)
        and (cand.pixel_hash is None or cand.width is None or cand.height is None)
    ]
    decoded_map = decode_pixel_hashes_batch(need_hash_paths) if need_hash_paths else {}

    survivors: list[PipelineCandidate] = []
    total = len(candidates)
    for idx, cand in enumerate(candidates, start=1):
        if on_progress is not None:
            on_progress(
                ProgressEvent(
                    stage="stage2_pixel_hash",
                    processed_count=idx,
                    total_count=total,
                    current_item=str(cand.current_path),
                    message=f"Hashing & scoring {cand.current_path.name}",
                )
            )
        if is_pixel_hash_supported(cand.format_ext) and (
            cand.pixel_hash is None or cand.width is None or cand.height is None
        ):
            decoded_res = decoded_map[cand.current_path]
            if not isinstance(decoded_res, DecodedImageInfo):
                review_actions.append(
                    allocator.allocate_quarantine_for_candidate(
                        cand, "corrupted", f"pixel_decode_failed: {decoded_res}"
                    )
                )
                continue
            cand.pixel_hash = decoded_res.pixel_hash
            cand.width = decoded_res.width
            cand.height = decoded_res.height

        ext_info = extract_candidate_date(cand, batch_tz=batch_tz, now_utc=now_utc)
        cand.exif_completeness_score = compute_exif_completeness_score(
            cand.tags,
            has_valid_dto=ext_info.has_valid_dto_for_exif_score,
            gps_coords=cand.gps_coords,
        )
        survivors.append(cand)
    return survivors


def _dedup_tie_sort_key(cand: PipelineCandidate) -> tuple[int, int, str, str]:
    return (
        -cand.exif_completeness_score,
        -cand.file_size,
        normalize_nfc_casefold(cand.source_path.name),
        normalize_nfc_casefold(str(cand.source_path)),
    )


def run_stage2_dedup(
    candidates: list[PipelineCandidate],
    archive_items: Sequence[ArchiveItemRecord],
    allocator: StagingDestinationAllocator,
    review_actions: list[PlannedAction],
) -> list[PipelineCandidate]:
    """Deduplicate active batch against read-only <ARCHIVE_ROOT> and within batch (Stage 2)."""
    by_archive_sha: dict[str, ArchiveItemRecord] = {}
    by_archive_pixel: dict[str, ArchiveItemRecord] = {}
    for row in archive_items:
        if row.is_unreadable:
            continue
        if row.original_sha256:
            by_archive_sha.setdefault(row.original_sha256, row)
        if row.post_edit_sha256:
            by_archive_sha.setdefault(row.post_edit_sha256, row)
        if row.pixel_hash:
            by_archive_pixel.setdefault(row.pixel_hash, row)

    # 1. Compare against read-only <ARCHIVE_ROOT> first
    after_archive: list[PipelineCandidate] = []
    for cand in candidates:
        matched = by_archive_sha.get(cand.original_sha256)
        match_reason = "duplicate_archive_byte_exact"
        if matched is None and cand.pixel_hash is not None:
            matched = by_archive_pixel.get(cand.pixel_hash)
            match_reason = "duplicate_archive_pixel_exact"
        if matched is not None:
            cand.richer_exif_for_phase2 = (
                cand.exif_completeness_score > matched.exif_completeness_score
            )
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(cand, "duplicates", match_reason)
            )
        else:
            after_archive.append(cand)

    # 2. Within active batch: byte_exact first
    sha_groups: dict[str, list[PipelineCandidate]] = defaultdict(list)
    for cand in after_archive:
        sha_groups[cand.original_sha256].append(cand)

    after_byte: list[PipelineCandidate] = []
    for group in sha_groups.values():
        if len(group) == 1:
            after_byte.append(group[0])
            continue
        ordered = sorted(group, key=_dedup_tie_sort_key)
        after_byte.append(ordered[0])
        for loser in ordered[1:]:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    loser, "duplicates", "duplicate_batch_byte_exact"
                )
            )

    # 3. Within active batch: pixel_exact second (standard photos only)
    pixel_groups: dict[str, list[PipelineCandidate]] = defaultdict(list)
    non_pixel_survivors: list[PipelineCandidate] = []
    for cand in after_byte:
        if cand.pixel_hash is not None:
            pixel_groups[cand.pixel_hash].append(cand)
        else:
            non_pixel_survivors.append(cand)

    final_survivors = list(non_pixel_survivors)
    for group in pixel_groups.values():
        if len(group) == 1:
            final_survivors.append(group[0])
            continue
        ordered = sorted(group, key=_dedup_tie_sort_key)
        final_survivors.append(ordered[0])
        for loser in ordered[1:]:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    loser, "duplicates", "duplicate_batch_pixel_exact"
                )
            )

    order_index = {cand.item_id: idx for idx, cand in enumerate(candidates)}
    final_survivors.sort(key=lambda c: order_index[c.item_id])
    return final_survivors


def quarantine_existing_needs_date_row(
    row: StagingJournalRecord,
    config: RuntimeConfig,
    allocator: StagingDestinationAllocator,
    review_actions: list[PlannedAction],
    referenced_needs_date_paths: list[Path],
    *,
    bucket: str,
    reason: str,
) -> None:
    """Emit PlannedAction moving an existing NEEDS_DATE row (+ bound .xmp) into _review/*."""
    cur_p = Path(row.current_path)
    xmp_p = Path(row.xmp_source_path) if row.xmp_source_path else None
    referenced_needs_date_paths.append(cur_p)
    if xmp_p is not None:
        referenced_needs_date_paths.append(xmp_p)

    bucket_dir = config.review_bucket_dir(bucket)
    media_dst, xmp_dst = allocator.allocate_staging_pair(
        bucket_dir, cur_p.name, row.original_sha256, row.original_xmp_sha256
    )
    import json

    review_actions.append(
        PlannedAction(
            item_id=row.item_id,
            item_type=row.item_type,
            source_path=row.source_path,
            current_path=row.current_path,
            target_path=str(media_dst),
            xmp_source_path=row.xmp_source_path,
            xmp_target_path=str(xmp_dst) if xmp_dst else None,
            planned_action="QUARANTINE",
            review_bucket=bucket,  # type: ignore[arg-type]
            needs_date_batch_id=row.needs_date_batch_id,
            original_inbox_folder=row.original_inbox_folder,
            anomaly_reasons=list(json.loads(row.anomaly_reasons_json)),
            pre_1995_confirmed=row.pre_1995_confirmed,
            richer_exif_for_phase2=row.richer_exif_for_phase2,
            original_sha256=row.original_sha256,
            original_xmp_sha256=row.original_xmp_sha256,
            file_size=row.file_size,
            pixel_hash=row.pixel_hash,
            width=row.width,
            height=row.height,
            exif_make=row.exif_make,
            exif_model=row.exif_model,
            exif_completeness_score=row.exif_completeness_score,
            content_identifier=row.content_identifier,
            original_exif_date=row.original_exif_date,
            date_precision=row.date_precision,
            date_source=row.date_source,
            approx_bucket=row.approx_bucket,
            resolved_timestamp=row.resolved_timestamp,
            counter_seq=row.counter_seq,
            requires_staged_write=False,
            media_type="video"
            if cur_p.suffix.lower() in {".mov", ".mp4", ".m4v", ".3gp", ".avi", ".mpg", ".mpeg"}
            else "photo",
            format_ext=cur_p.suffix.lower(),
            reason=reason,
        )
    )


def run_stage5a_needs_date_dedup(
    candidates: list[PipelineCandidate],
    remaining_needs_date_rows: Sequence[StagingJournalRecord],
    config: RuntimeConfig,
    allocator: StagingDestinationAllocator,
    review_actions: list[PlannedAction],
    referenced_needs_date_paths: list[Path],
    quarantined_needs_date_ids: set[str],
) -> list[PipelineCandidate]:
    """Stage 5a DEC-034 deduplication between active batch and remaining NEEDS_DATE items."""
    by_nd_sha: dict[str, list[StagingJournalRecord]] = defaultdict(list)
    by_nd_pixel: dict[str, list[StagingJournalRecord]] = defaultdict(list)
    for row in remaining_needs_date_rows:
        if row.item_id in quarantined_needs_date_ids:
            continue
        by_nd_sha[row.original_sha256].append(row)
        if row.pixel_hash:
            by_nd_pixel[row.pixel_hash].append(row)

    survivors: list[PipelineCandidate] = []
    for cand in candidates:
        matched_rows: list[StagingJournalRecord] = []
        for r in by_nd_sha.get(cand.original_sha256, []):
            if r.item_id not in quarantined_needs_date_ids:
                matched_rows.append(r)
        if cand.pixel_hash:
            for r in by_nd_pixel.get(cand.pixel_hash, []):
                if r.item_id not in quarantined_needs_date_ids and r not in matched_rows:
                    matched_rows.append(r)

        if not matched_rows:
            survivors.append(cand)
            continue

        is_clean = not cand.anomaly_reasons and not any(
            r in TIER1_ANOMALIES for r in cand.anomaly_reasons
        )
        if is_clean:
            # Clean incoming wins -> quarantine existing NEEDS_DATE match(es) to _review/duplicates/
            for nd_row in matched_rows:
                quarantined_needs_date_ids.add(nd_row.item_id)
                quarantine_existing_needs_date_row(
                    nd_row,
                    config,
                    allocator,
                    review_actions,
                    referenced_needs_date_paths,
                    bucket="duplicates",
                    reason="superseded_by_clean_inbox_duplicate",
                )
            survivors.append(cand)
        else:
            # Incoming has Tier 1/2 anomalies -> existing stays; incoming goes to duplicates
            for nd_row in matched_rows:
                referenced_needs_date_paths.append(Path(nd_row.current_path))
                if nd_row.xmp_source_path:
                    referenced_needs_date_paths.append(Path(nd_row.xmp_source_path))
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand, "duplicates", "duplicate_of_existing_needs_date_with_anomalies"
                )
            )
    return survivors
