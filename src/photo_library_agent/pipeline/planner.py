"""Full M1.1 read-only pipeline planner entrypoints (Stages 1-5a, 7b & NEEDS_DATE re-entry)."""

from __future__ import annotations

import json
import stat
import uuid
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    CleanupAction,
    DryRunPlan,
    MediaType,
    NeedsDateBatch,
    NeedsDateFilter,
    NeedsDateItem,
    NeedsDateResolution,
    PlannedAction,
    PlanWarning,
    ProgressEvent,
    StagingJournalRecord,
)
from photo_library_agent.db.store import LibraryDB
from photo_library_agent.errors import PolicyError
from photo_library_agent.guardrails.policy import GuardrailsPolicy
from photo_library_agent.pipeline.naming import assign_archive_destinations_stage7b
from photo_library_agent.pipeline.stage1_hygiene import (
    PipelineCandidate,
    StagingDestinationAllocator,
    run_stage1_hygiene,
)
from photo_library_agent.pipeline.stage2_dedup import (
    compute_pixel_hashes_and_exif_scores,
    populate_missing_needs_date_phashes,
    run_stage2_dedup,
    run_stage5a_needs_date_dedup,
)
from photo_library_agent.pipeline.stage3_clutter import run_stage3_clutter
from photo_library_agent.pipeline.stage4_companions import (
    cross_folder_raw_still_match,
    pairs_have_conflict,
    run_stage4_companions,
)
from photo_library_agent.pipeline.stage5_dates import (
    InitialDateExtraction,
    extract_candidate_date,
    parse_filename_timestamp,
    resolve_needs_date_candidates,
    run_stage5_dates,
    validate_needs_date_resolution_args,
)
from photo_library_agent.pipeline.stage6_variants_bursts import (
    run_stage5b_tier12_variants,
    run_stage6_bursts_and_variants,
)
from photo_library_agent.pipeline.stage7_quality import run_stage7_quality
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.magic_bytes import VIDEO_EXTS
from photo_library_agent.tools.vlm_provider import LocalModelProvider, VLMProviderError

PLAN_TTL_HOURS = 24


def _unload_vlm_safely(vlm_provider: LocalModelProvider | None) -> None:
    if vlm_provider is None:
        return
    with suppress(VLMProviderError):
        vlm_provider.unload_model()


def plan_inbox(
    config: RuntimeConfig,
    db: LibraryDB,
    guardrails: GuardrailsPolicy,
    exiftool: ExifToolBatchAdapter,
    *,
    vlm_provider: LocalModelProvider | None = None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> DryRunPlan:
    """Build read-only DryRunPlan for _inbox/ through Stages 1-7b."""
    prefs = guardrails.resolve_preference_snapshot(db.list_preference_rows())
    archive_items = db.list_archive_items()
    archive_table = db.build_archive_comparison_table(archive_items)
    existing_nd_rows = db.list_staging_journal_by_states(["NEEDS_DATE"])

    allocator = StagingDestinationAllocator(config)
    referenced_needs_date_paths: list[Path] = []
    quarantined_needs_date_ids: set[str] = set()
    warnings: list[PlanWarning] = []

    _unload_vlm_safely(vlm_provider)
    try:
        # Stage 1: Hygiene, 4 KB magic bytes, ExifTool verification, and XMP binding
        s1 = run_stage1_hygiene(config, guardrails, exiftool, allocator, on_progress=on_progress)
        review_actions: list[PlannedAction] = list(s1.review_actions)
        cleanup_actions: list[CleanupAction] = list(s1.cleanup_actions)
        warnings.extend(s1.warnings)

        # Stage 2: Pixel hashing, EXIF score, byte_exact + pixel_exact deduplication (+ pHash/RAW)
        s2_scored = compute_pixel_hashes_and_exif_scores(
            s1.candidates,
            allocator,
            review_actions,
            batch_tz=config.batch_tz,
            include_phash=True,
            exiftool=exiftool,
            on_progress=on_progress,
        )
        s2_survivors = run_stage2_dedup(s2_scored, archive_items, allocator, review_actions)

        # Lazy backfill perceptual hashes on M1.1 NEEDS_DATE rows; isolate corrupt payloads
        existing_nd_rows = populate_missing_needs_date_phashes(
            existing_nd_rows,
            config,
            db,
            exiftool,
            allocator=allocator,
            review_actions=review_actions,
            referenced_needs_date_paths=referenced_needs_date_paths,
            quarantined_needs_date_ids=quarantined_needs_date_ids,
        )

        # Stage 3: Deterministic + VLM clutter + companion cascade (clutter > variants)
        s3_survivors = run_stage3_clutter(
            s2_survivors,
            existing_nd_rows,
            config,
            exiftool,
            allocator,
            review_actions,
            referenced_needs_date_paths,
            quarantined_needs_date_ids,
            mode="INBOX",
            pairs_have_conflict_fn=pairs_have_conflict,
            cross_folder_raw_match_fn=lambda a, r: cross_folder_raw_still_match(
                a, r, variant_similarity_threshold=prefs.variant_similarity_threshold
            ),
            vlm_provider=vlm_provider,
            warnings=warnings,
            on_progress=on_progress,
        )

        # Stage 4: Companions (Live .mov <= 5s, same-folder + cross-folder RAW+JPEG, DEC-045)
        s4_survivors = run_stage4_companions(
            s3_survivors,
            archive_items,
            existing_nd_rows,
            config,
            exiftool,
            allocator,
            review_actions,
            referenced_needs_date_paths,
            quarantined_needs_date_ids,
            mode="INBOX",
            batch_tz=config.batch_tz,
            variant_similarity_threshold=prefs.variant_similarity_threshold,
        )

        # Stage 5: Date extraction, TZ localization & Tier 1/2 anomaly detection
        if on_progress is not None:
            on_progress(
                ProgressEvent(
                    stage="stage5_dates",
                    processed_count=0,
                    total_count=len(s4_survivors),
                    current_item=None,
                    message="Extracting capture dates and running two-tier anomaly checks.",
                )
            )
        run_stage5_dates(s4_survivors, batch_tz=config.batch_tz, evaluate_contextual_anomalies=True)

        # Stage 5a: _inbox/ <-> _needs_date/ exact/pixel deduplication (DEC-034)
        s5a_survivors = run_stage5a_needs_date_dedup(
            s4_survivors,
            existing_nd_rows,
            config,
            allocator,
            review_actions,
            referenced_needs_date_paths,
            quarantined_needs_date_ids,
        )

        # Split clean archive-bound vs Tier 1/2 _needs_date/ items
        clean_archive_cands: list[PipelineCandidate] = []
        needs_date_cands_raw: list[PipelineCandidate] = []
        for cand in s5a_survivors:
            if cand.anomaly_reasons:
                needs_date_cands_raw.append(cand)
            else:
                clean_archive_cands.append(cand)

        # Stage 5b: Visual variant deduplication across Tier 1/2 items before _needs_date/
        needs_date_cands_5b = run_stage5b_tier12_variants(
            needs_date_cands_raw,
            archive_table,
            existing_nd_rows,
            config,
            allocator,
            review_actions,
            referenced_needs_date_paths,
            quarantined_needs_date_ids,
            variant_similarity_threshold=prefs.variant_similarity_threshold,
        )

        # Stage 6: Step 6a (bursts) -> Step 6b (global variants incl. Tier 1/2) -> Step 6c (keeper)
        s6_survivors, needs_date_cands = run_stage6_bursts_and_variants(
            clean_archive_cands,
            archive_table,
            existing_nd_rows,
            config,
            exiftool,
            allocator,
            review_actions,
            referenced_needs_date_paths,
            quarantined_needs_date_ids,
            mode="INBOX",
            variant_similarity_threshold=prefs.variant_similarity_threshold,
            burst_similarity_threshold=prefs.burst_similarity_threshold,
            tier12_needs_date_cands=needs_date_cands_5b,
            vlm_provider=vlm_provider,
            warnings=warnings,
            on_progress=on_progress,
        )
        del archive_table

        # Stage 7: Deterministic blur & exposure + VLM bad_framing quality gate
        s7_survivors = run_stage7_quality(
            s6_survivors,
            exiftool,
            allocator,
            review_actions,
            blur_laplacian_threshold=prefs.blur_laplacian_threshold,
            exposure_clip_ratio_threshold=prefs.exposure_clip_ratio,
            vlm_provider=vlm_provider,
            warnings=warnings,
            on_progress=on_progress,
        )

        needs_date_actions: list[PlannedAction] = []
        if needs_date_cands:
            batch_id = str(uuid.uuid4())
            for cand in needs_date_cands:
                cand.needs_date_batch_id = batch_id
                nd_dst, nd_xmp_dst = allocator.allocate_staging_pair(
                    config.needs_date_dir,
                    cand.current_path.name,
                    cand.original_sha256,
                    cand.xmp_sha256 if cand.xmp_source_path is not None else None,
                )
                needs_date_actions.append(
                    PlannedAction(
                        item_id=cand.item_id,
                        item_type="MEDIA",
                        source_path=str(cand.source_path),
                        current_path=str(cand.current_path),
                        target_path=str(nd_dst),
                        xmp_source_path=str(cand.xmp_source_path) if cand.xmp_source_path else None,
                        xmp_target_path=str(nd_xmp_dst) if nd_xmp_dst else None,
                        planned_action="NEEDS_DATE",
                        needs_date_batch_id=batch_id,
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
                        requires_staged_write=False,
                        media_type=cand.media_type,
                        format_ext=cand.format_ext,
                        target_tz=cand.target_tz,
                        reason="needs_date:" + ",".join(cand.anomaly_reasons),
                    )
                )

        # Stage 7b: Canonical archive paths, VLM/M1.1 approx allocation & archive collisions
        archive_actions = assign_archive_destinations_stage7b(
            s7_survivors,
            archive_items,
            config,
            db,
            allocator,
            warnings,
            exiftool=exiftool,
            vlm_provider=vlm_provider,
        )
    finally:
        _unload_vlm_safely(vlm_provider)

    now = datetime.now(UTC)
    meta = db.get_index_metadata()
    scope = guardrails.scan_scope_snapshot(
        mode="INBOX", needs_date_paths=referenced_needs_date_paths
    )
    plan = DryRunPlan(
        plan_token=str(uuid.uuid4()),
        created_at=now,
        expires_at=now + timedelta(hours=PLAN_TTL_HOURS),
        index_version=meta.index_version,
        mode="INBOX",
        source_scope=scope,
        archive_actions=archive_actions,
        review_actions=review_actions,
        needs_date_actions=needs_date_actions,
        cleanup_actions=cleanup_actions,
        warnings=warnings,
    )
    db.save_dry_run_plan(plan)
    return plan


def plan_reentry(
    config: RuntimeConfig,
    db: LibraryDB,
    guardrails: GuardrailsPolicy,
    exiftool: ExifToolBatchAdapter,
    batch: NeedsDateBatch,
    resolution: NeedsDateResolution,
    *,
    vlm_provider: LocalModelProvider | None = None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> DryRunPlan:
    """Build read-only DryRunPlan for NEEDS_DATE_REENTRY per DEC-023 / DEC-039 / DEC-053."""
    validate_needs_date_resolution_args(resolution)

    if not batch.items:
        raise PolicyError("No _needs_date items matched the provided filter criteria.")

    prefs = guardrails.resolve_preference_snapshot(db.list_preference_rows())

    all_nd_rows = db.list_staging_journal_by_states(["NEEDS_DATE"])
    nd_by_id = {row.item_id: row for row in all_nd_rows}
    selected_rows: list[StagingJournalRecord] = []
    selected_paths: list[Path] = []
    needs_dir = config.needs_date_dir

    for item in batch.items:
        row = nd_by_id.get(item.item_id)
        if row is None:
            raise PolicyError(f"Selected item {item.item_id} is no longer in NEEDS_DATE state.")
        cur_p = Path(row.current_path)
        guardrails.assert_within_sandbox(cur_p, needs_dir)
        try:
            lst = cur_p.lstat()
        except OSError as exc:
            raise PolicyError(f"Selected _needs_date file missing: {cur_p}") from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            raise PolicyError(f"Selected _needs_date file is not a regular file: {cur_p}")
        selected_rows.append(row)
        selected_paths.append(cur_p)
        if row.xmp_source_path:
            xmp_p = Path(row.xmp_source_path)
            guardrails.assert_within_sandbox(xmp_p, needs_dir)
            selected_paths.append(xmp_p)

    selected_ids = {r.item_id for r in selected_rows}
    remaining_nd_rows = [r for r in all_nd_rows if r.item_id not in selected_ids]

    # Batch-read live EXIF/XMP metadata for selected items
    media_paths = [Path(r.current_path) for r in selected_rows]
    xmp_paths = sorted({Path(r.xmp_source_path) for r in selected_rows if r.xmp_source_path})
    tags_map, err_map = exiftool.read_tags_batch(media_paths)
    xmp_tags_map, xmp_err_map = exiftool.read_tags_batch(xmp_paths) if xmp_paths else ({}, {})

    allocator = StagingDestinationAllocator(config)
    review_actions: list[PlannedAction] = []
    warnings: list[PlanWarning] = []
    candidates: list[PipelineCandidate] = []
    extractions: dict[str, InitialDateExtraction] = {}

    for row in selected_rows:
        cur_p = Path(row.current_path)
        row_xmp_p = Path(row.xmp_source_path) if row.xmp_source_path else None
        ext = cur_p.suffix.lower()
        mtype: MediaType = "video" if ext in VIDEO_EXTS else "photo"
        cand = PipelineCandidate(
            item_id=row.item_id,
            scope="needs_date",
            source_path=Path(row.source_path),
            current_path=cur_p,
            original_inbox_folder=row.original_inbox_folder or ".",
            file_size=cur_p.lstat().st_size,
            mtime_ns=cur_p.lstat().st_mtime_ns,
            media_type=mtype,
            format_ext=ext,
            original_sha256=row.original_sha256,
            xmp_source_path=row_xmp_p,
            xmp_sha256=row.original_xmp_sha256,
            pixel_hash=row.pixel_hash,
            perceptual_hash=row.perceptual_hash,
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
            pre_1995_confirmed=row.pre_1995_confirmed,
            anomaly_reasons=list(json.loads(row.anomaly_reasons_json)),
            needs_date_batch_id=row.needs_date_batch_id,
            raw_journal_row=row,
        )
        media_err = err_map.get(cur_p)
        xmp_err = xmp_err_map.get(row_xmp_p) if row_xmp_p is not None else None
        if media_err is not None or xmp_err is not None:
            err_msg = str(media_err or xmp_err)
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand, "corrupted", f"reentry_corrupt: {err_msg}"
                )
            )
            continue
        if cur_p in tags_map:
            cand.populate_exif_fields(tags_map[cur_p])
        if row_xmp_p is not None and row_xmp_p in xmp_tags_map:
            cand.xmp_tags = dict(xmp_tags_map[row_xmp_p])
        candidates.append(cand)

    _unload_vlm_safely(vlm_provider)
    try:
        scored = compute_pixel_hashes_and_exif_scores(
            candidates,
            allocator,
            review_actions,
            batch_tz=config.batch_tz,
            include_phash=True,
            exiftool=exiftool,
            on_progress=on_progress,
        )

        # Extract tag facts WITHOUT re-running Tier 2 contextual checks (DEC-023)
        for cand in scored:
            ext_info = extract_candidate_date(cand, batch_tz=config.batch_tz)
            extractions[cand.item_id] = ext_info
            if cand.resolved_timestamp is None and ext_info.resolved_local is not None:
                cand.resolved_timestamp = ext_info.resolved_local.isoformat()
            if cand.target_tz is None:
                cand.target_tz = ext_info.target_tz
            if cand.date_source is None:
                cand.date_source = ext_info.date_source
            if cand.date_precision is None:
                cand.date_precision = ext_info.date_precision
            if cand.original_exif_date is None:
                cand.original_exif_date = ext_info.original_exif_date

        resolve_needs_date_candidates(scored, extractions, resolution, batch_tz=config.batch_tz)

        archive_items = db.list_archive_items()
        archive_table = db.build_archive_comparison_table(archive_items)
        referenced_needs_date_paths: list[Path] = []
        quarantined_needs_date_ids: set[str] = set()
        remaining_nd_rows = populate_missing_needs_date_phashes(
            remaining_nd_rows,
            config,
            db,
            exiftool,
            allocator=allocator,
            review_actions=review_actions,
            referenced_needs_date_paths=referenced_needs_date_paths,
            quarantined_needs_date_ids=quarantined_needs_date_ids,
        )

        # Run strictly scoped Stage 2 -> 3 -> 4 -> 5a -> 6 -> 7 -> 7b (DEC-053 / DEC-054)
        s2_survivors = run_stage2_dedup(scored, archive_items, allocator, review_actions)
        s3_survivors = run_stage3_clutter(
            s2_survivors,
            (),
            config,
            exiftool,
            allocator,
            review_actions,
            referenced_needs_date_paths,
            quarantined_needs_date_ids,
            mode="NEEDS_DATE_REENTRY",
            pairs_have_conflict_fn=pairs_have_conflict,
            cross_folder_raw_match_fn=lambda a, r: cross_folder_raw_still_match(
                a, r, variant_similarity_threshold=prefs.variant_similarity_threshold
            ),
            vlm_provider=vlm_provider,
            warnings=warnings,
            on_progress=on_progress,
        )
        s4_survivors = run_stage4_companions(
            s3_survivors,
            archive_items,
            (),
            config,
            exiftool,
            allocator,
            review_actions,
            referenced_needs_date_paths,
            quarantined_needs_date_ids,
            mode="NEEDS_DATE_REENTRY",
            batch_tz=config.batch_tz,
            variant_similarity_threshold=prefs.variant_similarity_threshold,
        )
        s5a_survivors = run_stage5a_needs_date_dedup(
            s4_survivors,
            remaining_nd_rows,
            config,
            allocator,
            review_actions,
            referenced_needs_date_paths,
            quarantined_needs_date_ids,
        )
        s6_survivors, _unused_tier12 = run_stage6_bursts_and_variants(
            s5a_survivors,
            archive_table,
            remaining_nd_rows,
            config,
            exiftool,
            allocator,
            review_actions,
            referenced_needs_date_paths,
            quarantined_needs_date_ids,
            mode="NEEDS_DATE_REENTRY",
            variant_similarity_threshold=prefs.variant_similarity_threshold,
            burst_similarity_threshold=prefs.burst_similarity_threshold,
            vlm_provider=vlm_provider,
            warnings=warnings,
            on_progress=on_progress,
        )
        del archive_table
        s7_survivors = run_stage7_quality(
            s6_survivors,
            exiftool,
            allocator,
            review_actions,
            blur_laplacian_threshold=prefs.blur_laplacian_threshold,
            exposure_clip_ratio_threshold=prefs.exposure_clip_ratio,
            vlm_provider=vlm_provider,
            warnings=warnings,
            on_progress=on_progress,
        )

        archive_actions = assign_archive_destinations_stage7b(
            s7_survivors,
            archive_items,
            config,
            db,
            allocator,
            warnings,
            exiftool=exiftool,
            vlm_provider=vlm_provider,
        )
    finally:
        _unload_vlm_safely(vlm_provider)

    now = datetime.now(UTC)
    meta = db.get_index_metadata()
    all_scoped_nd = [*selected_paths, *referenced_needs_date_paths]
    scope = guardrails.scan_scope_snapshot(
        mode="NEEDS_DATE_REENTRY", needs_date_paths=all_scoped_nd
    )
    plan = DryRunPlan(
        plan_token=str(uuid.uuid4()),
        created_at=now,
        expires_at=now + timedelta(hours=PLAN_TTL_HOURS),
        index_version=meta.index_version,
        mode="NEEDS_DATE_REENTRY",
        source_scope=scope,
        archive_actions=archive_actions,
        review_actions=review_actions,
        needs_date_actions=[],
        cleanup_actions=[],
        warnings=warnings,
    )
    db.save_dry_run_plan(plan)
    return plan


def filter_needs_date_items(db: LibraryDB, filter_criteria: NeedsDateFilter) -> NeedsDateBatch:
    """Query active NEEDS_DATE rows from staging_journal matching filter_criteria."""
    rows = db.list_staging_journal_by_states(["NEEDS_DATE"])
    matched: list[NeedsDateItem] = []
    id_set = set(filter_criteria.item_ids) if filter_criteria.item_ids is not None else None
    folder_timestamps: dict[str, set[str]] = {}
    for row in rows:
        ts_val = row.resolved_timestamp or row.original_exif_date
        if ts_val:
            folder_key = row.original_inbox_folder or "."
            folder_timestamps.setdefault(folder_key, set()).add(ts_val)

    for row in rows:
        if filter_criteria.batch_id and row.needs_date_batch_id != filter_criteria.batch_id:
            continue
        if filter_criteria.folder and row.original_inbox_folder != filter_criteria.folder:
            continue
        camera = " ".join(part for part in (row.exif_make, row.exif_model) if part).strip() or None
        if filter_criteria.camera and (
            camera is None or filter_criteria.camera.lower() not in camera.lower()
        ):
            continue
        reasons: list[str] = json.loads(row.anomaly_reasons_json)
        if filter_criteria.reason and filter_criteria.reason not in reasons:
            continue
        if id_set is not None and row.item_id not in id_set:
            continue

        fn_hint = parse_filename_timestamp(Path(row.source_path).name)
        hints: dict[str, object] = {}
        if row.original_inbox_folder:
            hints["original_inbox_folder"] = row.original_inbox_folder
        cur_path = Path(row.current_path)
        try:
            st = cur_path.lstat()
        except OSError:
            st = None
        if st is not None and not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode):
            try:
                hints["file_mtime"] = (
                    datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds")
                )
            except (OverflowError, OSError, ValueError):
                hints["file_mtime"] = "out_of_range"
        if fn_hint is not None:
            hints["filename_timestamp_hint"] = fn_hint.isoformat()
        if row.original_exif_date:
            hints["original_exif_date"] = row.original_exif_date
        own_ts = row.resolved_timestamp or row.original_exif_date
        sibling_ts = sorted(
            ts for ts in folder_timestamps.get(row.original_inbox_folder or ".", ()) if ts != own_ts
        )
        if sibling_ts:
            hints["neighboring_timestamps"] = sibling_ts[:5]

        matched.append(
            NeedsDateItem(
                item_id=row.item_id,
                source_path=row.source_path,
                current_path=row.current_path,
                xmp_source_path=row.xmp_source_path,
                original_inbox_folder=row.original_inbox_folder,
                anomaly_reasons=reasons,
                camera=camera,
                current_timestamp=row.resolved_timestamp or row.original_exif_date,
                date_source=row.date_source,
                candidate_hints=hints,
            )
        )

    batch_id = filter_criteria.batch_id or "filtered"
    return NeedsDateBatch(
        needs_date_batch_id=batch_id,
        filter_criteria=filter_criteria,
        items=matched,
    )
