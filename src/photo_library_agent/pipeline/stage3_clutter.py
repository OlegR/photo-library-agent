"""Stage 3 Clutter Filtering (M1.1 Deterministic Screenshots + M1.2 VLM) & Companion Cascade."""

from __future__ import annotations

import gc
from collections import defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    PlanMode,
    PlannedAction,
    PlanWarning,
    ProgressEvent,
    ReviewBucket,
    StagingJournalRecord,
    normalize_nfc_casefold,
)
from photo_library_agent.errors import VolumeIOError
from photo_library_agent.pipeline.naming import is_safe_regular_file
from photo_library_agent.pipeline.stage1_hygiene import (
    PipelineCandidate,
    StagingDestinationAllocator,
    clean_tag_str,
    extract_duration_seconds,
    get_tag,
)
from photo_library_agent.pipeline.stage2_dedup import quarantine_existing_needs_date_row
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.magic_bytes import RAW_EXTS
from photo_library_agent.tools.media_decoder import (
    MAX_VLM_CLUTTER_EDGE_PX,
    CorruptedImageError,
    encode_image_for_vlm,
)
from photo_library_agent.tools.vlm_provider import LocalModelProvider, VLMProviderError

# domain_rules.md §6.3 exact mobile + desktop Retina resolution matrix
_SCREENSHOT_DIMENSIONS: frozenset[tuple[int, int]] = frozenset(
    {
        # Mobile
        (750, 1334),
        (828, 1792),
        (1080, 1920),
        (1080, 2340),
        (1080, 2400),
        (1125, 2436),
        (1170, 2532),
        (1179, 2556),
        (1206, 2622),
        (1242, 2688),
        (1284, 2778),
        (1290, 2796),
        (1320, 2868),
        (1440, 3200),
        (1640, 2360),
        (2048, 2732),
        # Desktop / Mac Retina
        (1440, 900),
        (1512, 982),
        (1680, 1050),
        (1728, 1117),
        (1920, 1080),
        (2560, 1440),
        (2560, 1600),
        (2560, 1664),
        (2880, 1800),
        (2880, 1864),
        (3024, 1964),
        (3456, 2234),
        (3840, 2160),
        (5120, 2880),
    }
)

_SCREENSHOT_PREFIXES = (
    "screenshot_",
    "screenshot ",
    "screen shot ",
    normalize_nfc_casefold("Знімок екрана"),
    normalize_nfc_casefold("Скріншот"),
)


def classify_m11_screenshot(cand: PipelineCandidate) -> str | None:
    """Return screenshot match reason if cand is an M1.1 deterministic screenshot."""
    if cand.media_type != "photo":
        return None

    # Note: Do NOT check Apple:ImageCaptureType == 1 here — in Apple MakerNotes
    # (ExifTool Image::ExifTool::Apple), 1 == 'ProRAW' (camera photo), NOT Screenshot.
    user_comment = clean_tag_str(get_tag(cand.tags, "ExifIFD:UserComment", "EXIF:UserComment"))
    if user_comment and user_comment.casefold() == "screenshot":
        return "screenshot_exif_user_comment"

    for key in (
        "PNG:Software",
        "IFD0:Software",
        "EXIF:Software",
        "XMP-xmp:CreatorTool",
        "XMP:CreatorTool",
        "XMP-tiff:Software",
    ):
        val = clean_tag_str(get_tag(cand.tags, key))
        if val and ("screenshot" in val.casefold() or "screencapture" in val.casefold()):
            return f"screenshot_software_tag:{key}"

    name_cf = normalize_nfc_casefold(cand.source_path.name)
    for prefix in _SCREENSHOT_PREFIXES:
        if name_cf.startswith(prefix):
            return "screenshot_filename_prefix"

    # Non-camera .png matching screen dims (never .jpg in M1.1!)
    if (
        cand.format_ext == ".png"
        and cand.exif_make is None
        and cand.exif_model is None
        and cand.width is not None
        and cand.height is not None
        and (
            (cand.width, cand.height) in _SCREENSHOT_DIMENSIONS
            or (cand.height, cand.width) in _SCREENSHOT_DIMENSIONS
        )
    ):
        return f"screenshot_png_screen_dims:{cand.width}x{cand.height}"

    return None


def _base_stem_key(path_or_name: str) -> str:
    return normalize_nfc_casefold(Path(path_or_name).stem)


def run_stage3_clutter(
    candidates: list[PipelineCandidate],
    remaining_needs_date_rows: Sequence[StagingJournalRecord],
    config: RuntimeConfig,
    exiftool: ExifToolBatchAdapter,
    allocator: StagingDestinationAllocator,
    review_actions: list[PlannedAction],
    referenced_needs_date_paths: list[Path],
    quarantined_needs_date_ids: set[str],
    *,
    mode: PlanMode,
    pairs_have_conflict_fn: Callable[[PipelineCandidate, PipelineCandidate], bool],
    cross_folder_raw_match_fn: Callable[[PipelineCandidate, PipelineCandidate], bool] | None = None,
    vlm_provider: LocalModelProvider | None = None,
    warnings: list[PlanWarning] | None = None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> list[PipelineCandidate]:
    """Quarantine deterministic & VLM clutter (+ cascaded companions) to _review/*."""
    conflict_check = pairs_have_conflict_fn

    clutter_anchors: list[PipelineCandidate] = []
    quarantine_ids: set[str] = set()
    corrupt_ids: set[str] = set()
    buckets_by_id: dict[str, ReviewBucket] = {}
    reasons_by_id: dict[str, str] = {}

    for cand in candidates:
        reason = classify_m11_screenshot(cand)
        if reason is not None:
            clutter_anchors.append(cand)
            quarantine_ids.add(cand.item_id)
            buckets_by_id[cand.item_id] = "screenshots"
            reasons_by_id[cand.item_id] = reason

    if vlm_provider is not None:
        vlm_targets = [
            cand
            for cand in candidates
            if cand.media_type == "photo" and cand.item_id not in quarantine_ids
        ]
        if vlm_targets:
            gc.collect()
        total_vlm = len(vlm_targets)
        for idx, cand in enumerate(vlm_targets, start=1):
            if on_progress is not None:
                on_progress(
                    ProgressEvent(
                        stage="stage3_vlm_clutter",
                        processed_count=idx,
                        total_count=total_vlm,
                        current_item=str(cand.current_path),
                        message=f"Classifying clutter {cand.current_path.name}",
                    )
                )
            try:
                encoded = encode_image_for_vlm(
                    cand.current_path,
                    is_raw=(cand.format_ext in RAW_EXTS),
                    exiftool=exiftool,
                    max_edge_px=MAX_VLM_CLUTTER_EDGE_PX,
                )
            except VolumeIOError:
                raise
            except CorruptedImageError as exc:
                corrupt_ids.add(cand.item_id)
                quarantine_ids.add(cand.item_id)
                buckets_by_id[cand.item_id] = "corrupted"
                reasons_by_id[cand.item_id] = f"corrupt_during_vlm_clutter: {exc}"
                continue

            if encoded is None:
                # Valid RAW without embedded preview per DEC-049: skip VLM, keep photo.
                continue

            try:
                verdict = vlm_provider.classify_clutter(encoded, filename=cand.source_path.name)
            except VLMProviderError as exc:
                if warnings is not None:
                    warnings.append(
                        PlanWarning(
                            code="vlm_clutter_fallback",
                            message=f"VLM clutter classification fallback to normal_photo: {exc}",
                            path=str(cand.current_path),
                        )
                    )
                continue

            reason_code: str | None = None
            if verdict.category == "screenshot":
                reason_code = "vlm_screenshot"
            elif verdict.category == "photo_of_screen":
                reason_code = "vlm_photo_of_screen"
            elif verdict.category == "receipt":
                reason_code = "vlm_receipt"
            elif verdict.category == "document":
                reason_code = "vlm_document"
            elif verdict.category == "meme":
                reason_code = "vlm_meme"

            if reason_code is not None:
                clutter_anchors.append(cand)
                quarantine_ids.add(cand.item_id)
                buckets_by_id[cand.item_id] = "screenshots"
                reasons_by_id[cand.item_id] = reason_code

    if not clutter_anchors:
        if not corrupt_ids:
            return candidates
        clean_survivors: list[PipelineCandidate] = []
        for cand in candidates:
            if cand.item_id in corrupt_ids:
                review_actions.append(
                    allocator.allocate_quarantine_for_candidate(
                        cand, buckets_by_id[cand.item_id], reasons_by_id[cand.item_id]
                    )
                )
            else:
                clean_survivors.append(cand)
        return clean_survivors

    # Index non-clutter candidates for companion cascade matching
    surviving_mov_by_cid: dict[str, list[PipelineCandidate]] = defaultdict(list)
    surviving_raw_by_folder_stem: dict[tuple[str, str], list[PipelineCandidate]] = defaultdict(list)
    surviving_raw_all: list[PipelineCandidate] = []
    for cand in candidates:
        if cand.item_id in quarantine_ids:
            continue
        if (
            cand.media_type == "video"
            and cand.format_ext == ".mov"
            and cand.content_identifier
            and cand.duration_sec is not None
            and cand.duration_sec <= 5.0
        ):
            surviving_mov_by_cid[cand.content_identifier].append(cand)
        if cand.format_ext in RAW_EXTS:
            folder_key = normalize_nfc_casefold(cand.original_inbox_folder)
            stem_key = _base_stem_key(cand.source_path.name)
            surviving_raw_by_folder_stem[(folder_key, stem_key)].append(cand)
            surviving_raw_all.append(cand)

    cascaded_ids: set[str] = set()
    anchor_bucket_by_cid: dict[str, ReviewBucket] = {}
    anchor_folder_stems: dict[tuple[str, str], list[PipelineCandidate]] = defaultdict(list)
    for a in clutter_anchors:
        anchor_bucket = buckets_by_id[a.item_id]
        if a.content_identifier and a.content_identifier not in anchor_bucket_by_cid:
            anchor_bucket_by_cid[a.content_identifier] = anchor_bucket
        anchor_folder_stems[
            (normalize_nfc_casefold(a.original_inbox_folder), _base_stem_key(a.source_path.name))
        ].append(a)

    for anchor in clutter_anchors:
        anchor_bucket = buckets_by_id[anchor.item_id]
        mov_reason = (
            "screenshot_cascaded_live_mov"
            if anchor_bucket == "screenshots"
            else f"{anchor_bucket}_cascaded_live_mov"
        )
        raw_reason = (
            "screenshot_cascaded_raw"
            if anchor_bucket == "screenshots"
            else f"{anchor_bucket}_cascaded_raw"
        )
        if anchor.content_identifier:
            for mov in surviving_mov_by_cid.get(anchor.content_identifier, []):
                if (
                    mode == "NEEDS_DATE_REENTRY"
                    and mov.needs_date_batch_id != anchor.needs_date_batch_id
                ):
                    continue
                if mov.item_id not in cascaded_ids:
                    cascaded_ids.add(mov.item_id)
                    buckets_by_id[mov.item_id] = anchor_bucket
                    reasons_by_id[mov.item_id] = mov_reason

        key = (
            normalize_nfc_casefold(anchor.original_inbox_folder),
            _base_stem_key(anchor.source_path.name),
        )
        for raw in surviving_raw_by_folder_stem.get(key, []):
            if (
                mode == "NEEDS_DATE_REENTRY"
                and raw.needs_date_batch_id != anchor.needs_date_batch_id
            ):
                continue
            if raw.item_id not in cascaded_ids and not conflict_check(anchor, raw):
                cascaded_ids.add(raw.item_id)
                buckets_by_id[raw.item_id] = anchor_bucket
                reasons_by_id[raw.item_id] = raw_reason

        if cross_folder_raw_match_fn is not None:
            for raw in surviving_raw_all:
                if (
                    mode == "NEEDS_DATE_REENTRY"
                    and raw.needs_date_batch_id != anchor.needs_date_batch_id
                ):
                    continue
                if raw.item_id not in cascaded_ids and cross_folder_raw_match_fn(anchor, raw):
                    cascaded_ids.add(raw.item_id)
                    buckets_by_id[raw.item_id] = anchor_bucket
                    reasons_by_id[raw.item_id] = raw_reason

    # In INBOX mode only, also cascade clutter companions sitting in existing _needs_date/
    if mode == "INBOX" and (anchor_bucket_by_cid or anchor_folder_stems):
        nd_mov_candidates: list[tuple[StagingJournalRecord, ReviewBucket]] = []
        nd_raw_candidates: list[tuple[StagingJournalRecord, list[PipelineCandidate]]] = []
        for row in remaining_needs_date_rows:
            if row.item_id in quarantined_needs_date_ids:
                continue
            rp = Path(row.current_path)
            if not is_safe_regular_file(rp, config.needs_date_dir):
                continue
            ext = rp.suffix.lower()
            if (
                ext == ".mov"
                and row.content_identifier
                and row.content_identifier in anchor_bucket_by_cid
            ):
                nd_mov_candidates.append((row, anchor_bucket_by_cid[row.content_identifier]))
            elif ext in RAW_EXTS and row.original_inbox_folder:
                rkey = (
                    normalize_nfc_casefold(row.original_inbox_folder),
                    _base_stem_key(row.source_path),
                )
                if rkey in anchor_folder_stems:
                    nd_raw_candidates.append((row, anchor_folder_stems[rkey]))

        need_paths = [Path(r.current_path) for r, _ in nd_mov_candidates] + [
            Path(r.current_path) for r, _ in nd_raw_candidates
        ]
        if need_paths:
            nd_tags, nd_errs = exiftool.read_tags_batch(need_paths)
            for row, nd_bucket in nd_mov_candidates:
                rp = Path(row.current_path)
                if rp in nd_errs or rp not in nd_tags:
                    continue
                dur = extract_duration_seconds(nd_tags[rp])
                if dur is not None and dur <= 5.0:
                    quarantined_needs_date_ids.add(row.item_id)
                    nd_mov_reason = (
                        "screenshot_cascaded_live_mov"
                        if nd_bucket == "screenshots"
                        else f"{nd_bucket}_cascaded_live_mov"
                    )
                    quarantine_existing_needs_date_row(
                        row,
                        config,
                        allocator,
                        review_actions,
                        referenced_needs_date_paths,
                        bucket=nd_bucket,
                        reason=nd_mov_reason,
                    )
            for row, anchors in nd_raw_candidates:
                rp = Path(row.current_path)
                if rp in nd_errs or rp not in nd_tags:
                    continue
                raw_view = PipelineCandidate(
                    item_id=row.item_id,
                    scope="needs_date",
                    source_path=Path(row.source_path),
                    current_path=rp,
                    original_inbox_folder=row.original_inbox_folder or ".",
                    file_size=row.file_size,
                    mtime_ns=0,
                    media_type="photo",
                    format_ext=rp.suffix.lower(),
                    original_sha256=row.original_sha256,
                    width=row.width,
                    height=row.height,
                )
                raw_view.populate_exif_fields(nd_tags[rp])
                matched_anchor = next(
                    (anchor for anchor in anchors if not conflict_check(anchor, raw_view)),
                    None,
                )
                if matched_anchor is not None:
                    quarantined_needs_date_ids.add(row.item_id)
                    nd_bucket = buckets_by_id[matched_anchor.item_id]
                    nd_raw_reason = (
                        "screenshot_cascaded_raw"
                        if nd_bucket == "screenshots"
                        else f"{nd_bucket}_cascaded_raw"
                    )
                    quarantine_existing_needs_date_row(
                        row,
                        config,
                        allocator,
                        review_actions,
                        referenced_needs_date_paths,
                        bucket=nd_bucket,
                        reason=nd_raw_reason,
                    )

    survivors: list[PipelineCandidate] = []
    quarantine_all = quarantine_ids | cascaded_ids
    for cand in candidates:
        if cand.item_id in quarantine_all:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand, buckets_by_id[cand.item_id], reasons_by_id[cand.item_id]
                )
            )
        else:
            survivors.append(cand)
    return survivors
