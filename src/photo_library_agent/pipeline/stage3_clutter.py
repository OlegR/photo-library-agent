"""Stage 3 M1.1 Deterministic Screenshot Filtering & Companion Cascade (DEC-024, DEC-033)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    PlanMode,
    PlannedAction,
    StagingJournalRecord,
    normalize_nfc_casefold,
)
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

    img_capture = get_tag(cand.tags, "Apple:ImageCaptureType", "MakerNotes:ImageCaptureType")
    if img_capture is not None:
        try:
            if int(float(str(img_capture))) == 1:
                return "screenshot_apple_image_capture_type"
        except ValueError:
            pass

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


def _base_stem_key(path_or_name: str, is_source: bool = True) -> str:
    p = Path(path_or_name)
    stem = p.stem
    if not is_source and "__" in stem:
        # Needs-date filenames keep prefix stem, or source_path already keeps original stem
        pass
    return normalize_nfc_casefold(stem)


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
    pairs_have_conflict_fn: object,
) -> list[PipelineCandidate]:
    """Quarantine deterministic screenshots (+ cascaded companions) to _review/screenshots/."""
    from collections.abc import Callable

    conflict_check: Callable[[PipelineCandidate, PipelineCandidate], bool] = pairs_have_conflict_fn  # type: ignore[assignment]

    screenshot_anchors: list[PipelineCandidate] = []
    screenshot_ids: set[str] = set()
    reasons_by_id: dict[str, str] = {}

    for cand in candidates:
        reason = classify_m11_screenshot(cand)
        if reason is not None:
            screenshot_anchors.append(cand)
            screenshot_ids.add(cand.item_id)
            reasons_by_id[cand.item_id] = reason

    if not screenshot_anchors:
        return candidates

    # Index non-screenshot candidates for cascade matching
    surviving_mov_by_cid: dict[str, list[PipelineCandidate]] = defaultdict(list)
    surviving_raw_by_folder_stem: dict[tuple[str, str], list[PipelineCandidate]] = defaultdict(list)
    for cand in candidates:
        if cand.item_id in screenshot_ids:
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

    cascaded_ids: set[str] = set()
    anchor_cids = {a.content_identifier for a in screenshot_anchors if a.content_identifier}
    anchor_folder_stems: dict[tuple[str, str], list[PipelineCandidate]] = defaultdict(list)
    for a in screenshot_anchors:
        anchor_folder_stems[
            (normalize_nfc_casefold(a.original_inbox_folder), _base_stem_key(a.source_path.name))
        ].append(a)

    for anchor in screenshot_anchors:
        if anchor.content_identifier:
            for mov in surviving_mov_by_cid.get(anchor.content_identifier, []):
                if (
                    mode == "NEEDS_DATE_REENTRY"
                    and mov.needs_date_batch_id != anchor.needs_date_batch_id
                ):
                    continue
                if mov.item_id not in cascaded_ids:
                    cascaded_ids.add(mov.item_id)
                    reasons_by_id[mov.item_id] = "screenshot_cascaded_live_mov"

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
                reasons_by_id[raw.item_id] = "screenshot_cascaded_raw"

    # In INBOX mode only, also cascade screenshot companions sitting in existing _needs_date/
    if mode == "INBOX" and (anchor_cids or anchor_folder_stems):
        nd_mov_candidates: list[StagingJournalRecord] = []
        nd_raw_candidates: list[tuple[StagingJournalRecord, list[PipelineCandidate]]] = []
        for row in remaining_needs_date_rows:
            if row.item_id in quarantined_needs_date_ids:
                continue
            rp = Path(row.current_path)
            if not is_safe_regular_file(rp, config.needs_date_dir):
                continue
            ext = rp.suffix.lower()
            if ext == ".mov" and row.content_identifier and row.content_identifier in anchor_cids:
                nd_mov_candidates.append(row)
            elif ext in RAW_EXTS and row.original_inbox_folder:
                rkey = (
                    normalize_nfc_casefold(row.original_inbox_folder),
                    _base_stem_key(row.source_path),
                )
                if rkey in anchor_folder_stems:
                    nd_raw_candidates.append((row, anchor_folder_stems[rkey]))

        need_paths = [Path(r.current_path) for r in nd_mov_candidates] + [
            Path(r.current_path) for r, _ in nd_raw_candidates
        ]
        if need_paths:
            nd_tags, nd_errs = exiftool.read_tags_batch(need_paths)
            for row in nd_mov_candidates:
                rp = Path(row.current_path)
                if rp in nd_errs or rp not in nd_tags:
                    continue
                dur = extract_duration_seconds(nd_tags[rp])
                if dur is not None and dur <= 5.0:
                    quarantined_needs_date_ids.add(row.item_id)
                    quarantine_existing_needs_date_row(
                        row,
                        config,
                        allocator,
                        review_actions,
                        referenced_needs_date_paths,
                        bucket="screenshots",
                        reason="screenshot_cascaded_live_mov",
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
                if any(not conflict_check(anchor, raw_view) for anchor in anchors):
                    quarantined_needs_date_ids.add(row.item_id)
                    quarantine_existing_needs_date_row(
                        row,
                        config,
                        allocator,
                        review_actions,
                        referenced_needs_date_paths,
                        bucket="screenshots",
                        reason="screenshot_cascaded_raw",
                    )

    survivors: list[PipelineCandidate] = []
    quarantine_all = screenshot_ids | cascaded_ids
    for cand in candidates:
        if cand.item_id in quarantine_all:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand, "screenshots", reasons_by_id[cand.item_id]
                )
            )
        else:
            survivors.append(cand)
    return survivors
