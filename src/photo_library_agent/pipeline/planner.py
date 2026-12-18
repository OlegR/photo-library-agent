"""Walking skeleton read-only planner (Stages 1-7b entrypoints called directly by Core)."""

from __future__ import annotations

import json
import os
import stat
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    CleanupAction,
    DryRunPlan,
    NeedsDateBatch,
    NeedsDateFilter,
    NeedsDateItem,
    NeedsDateResolution,
    PlannedAction,
    PlanWarning,
    ProgressEvent,
    ReviewBucket,
    is_os_junk,
)
from photo_library_agent.db.store import LibraryDB
from photo_library_agent.errors import PolicyError
from photo_library_agent.guardrails.policy import GuardrailsPolicy
from photo_library_agent.pipeline.naming import collect_existing_dir_keys, resolve_staging_path
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.fs_tx import AtomicFS
from photo_library_agent.tools.magic_bytes import (
    inspect_magic_bytes,
    verify_exiftool_container_match,
)

PLAN_TTL_HOURS = 24


def plan_inbox(
    config: RuntimeConfig,
    db: LibraryDB,
    guardrails: GuardrailsPolicy,
    exiftool: ExifToolBatchAdapter,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> DryRunPlan:
    """Build read-only DryRunPlan for _inbox/ (Walking Skeleton Stage 1 hygiene + prefilter)."""
    inbox = config.inbox_dir
    cleanup_actions: list[CleanupAction] = []
    review_actions: list[PlannedAction] = []
    warnings: list[PlanWarning] = []
    reserved_keys: set[str] = set()
    existing_dir_cache: dict[Path, set[str]] = {}

    def _quarantine_dest(bucket: ReviewBucket, name: str, sha: str) -> Path:
        bucket_dir = config.review_bucket_dir(bucket)
        if bucket_dir not in existing_dir_cache:
            existing_dir_cache[bucket_dir] = collect_existing_dir_keys(bucket_dir)
        return resolve_staging_path(
            bucket_dir, name, sha, reserved_keys, existing_keys=existing_dir_cache[bucket_dir]
        )

    candidate_files: list[Path] = []
    if inbox.exists():
        for root, dirs, files in os.walk(inbox, followlinks=False):
            dirs.sort()
            files.sort()
            root_p = Path(root)
            for name in files:
                fp = root_p / name
                try:
                    lst = fp.lstat()
                except OSError:
                    warnings.append(
                        PlanWarning(
                            code="unreadable_inbox_entry",
                            message="Skipped unreadable directory entry.",
                            path=str(fp),
                        )
                    )
                    continue
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                    warnings.append(
                        PlanWarning(
                            code="symlink_or_special_skipped",
                            message="Skipped symlink or non-regular file in _inbox/.",
                            path=str(fp),
                        )
                    )
                    continue
                guardrails.assert_within_sandbox(fp, inbox)
                if is_os_junk(name):
                    cleanup_actions.append(CleanupAction(path=str(fp)))
                else:
                    candidate_files.append(fp)

    total = len(candidate_files)
    valid_media: list[Path] = []
    for idx, fp in enumerate(candidate_files, start=1):
        if on_progress is not None:
            on_progress(
                ProgressEvent(
                    stage="stage1_hygiene",
                    processed_count=idx,
                    total_count=total,
                    current_item=str(fp),
                    message=f"Inspecting magic bytes: {fp.name}",
                )
            )
        magic = inspect_magic_bytes(fp)
        if magic.status == "ok" and magic.kind in {"photo", "video"}:
            valid_media.append(fp)
            continue

        if magic.status == "ok" and magic.kind == "xmp":
            warnings.append(
                PlanWarning(
                    code="skeleton_unwired_xmp",
                    message="XMP pairing & staging pipeline activates in next M1.1 step.",
                    path=str(fp),
                )
            )
            continue

        bucket: ReviewBucket = "corrupted" if magic.status == "corrupted" else "unsupported"
        sha = AtomicFS.sha256_file(fp)
        st = fp.lstat()
        dest = _quarantine_dest(bucket, fp.name, sha)
        review_actions.append(
            PlannedAction(
                item_id=str(uuid.uuid4()),
                item_type="STANDALONE_XMP" if magic.kind == "xmp" else "MEDIA",
                source_path=str(fp),
                current_path=str(fp),
                target_path=str(dest),
                planned_action="QUARANTINE",
                review_bucket=bucket,
                original_sha256=sha,
                file_size=st.st_size,
                reason=magic.reason,
            )
        )

    if valid_media:
        tags_map, err_map = exiftool.read_tags_batch(valid_media)
        for fp in valid_media:
            if fp in err_map:
                sha = AtomicFS.sha256_file(fp)
                st = fp.lstat()
                dest = _quarantine_dest("corrupted", fp.name, sha)
                review_actions.append(
                    PlannedAction(
                        item_id=str(uuid.uuid4()),
                        item_type="MEDIA",
                        source_path=str(fp),
                        current_path=str(fp),
                        target_path=str(dest),
                        planned_action="QUARANTINE",
                        review_bucket="corrupted",
                        original_sha256=sha,
                        file_size=st.st_size,
                        reason=str(err_map[fp]),
                    )
                )
            elif not verify_exiftool_container_match(fp.suffix.lower(), tags_map[fp]):
                sha = AtomicFS.sha256_file(fp)
                st = fp.lstat()
                dest = _quarantine_dest("unsupported", fp.name, sha)
                review_actions.append(
                    PlannedAction(
                        item_id=str(uuid.uuid4()),
                        item_type="MEDIA",
                        source_path=str(fp),
                        current_path=str(fp),
                        target_path=str(dest),
                        planned_action="QUARANTINE",
                        review_bucket="unsupported",
                        original_sha256=sha,
                        file_size=st.st_size,
                        reason="exiftool_container_extension_mismatch",
                    )
                )
            else:
                warnings.append(
                    PlanWarning(
                        code="skeleton_stages_2_to_7b_pending",
                        message="Valid media inspected; Stages 2-7b activate in next M1.1 step.",
                        path=str(fp),
                    )
                )

    now = datetime.now(UTC)
    meta = db.get_index_metadata()
    scope = guardrails.scan_scope_snapshot(mode="INBOX")
    plan = DryRunPlan(
        plan_token=str(uuid.uuid4()),
        created_at=now,
        expires_at=now + timedelta(hours=PLAN_TTL_HOURS),
        index_version=meta.index_version,
        mode="INBOX",
        source_scope=scope,
        archive_actions=[],
        review_actions=review_actions,
        needs_date_actions=[],
        cleanup_actions=cleanup_actions,
        warnings=warnings,
    )
    db.save_dry_run_plan(plan)
    return plan


def plan_reentry(
    config: RuntimeConfig,
    db: LibraryDB,
    guardrails: GuardrailsPolicy,
    batch: NeedsDateBatch,
    resolution: NeedsDateResolution,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> DryRunPlan:
    """Build read-only DryRunPlan for NEEDS_DATE_REENTRY (Walking Skeleton)."""
    if resolution.action in {"assign_date", "assign_approx", "clock_shift", "tz_retag"} and (
        not resolution.value or not resolution.value.strip()
    ):
        raise PolicyError(f"Action {resolution.action} requires a non-empty value.")

    if not batch.items:
        raise PolicyError("No _needs_date items matched the provided filter criteria.")

    needs_paths: list[Path] = []
    for item in batch.items:
        needs_paths.append(Path(item.current_path))
        if item.xmp_source_path is not None:
            needs_paths.append(Path(item.xmp_source_path))

    if on_progress is not None:
        on_progress(
            ProgressEvent(
                stage="needs_date_reentry",
                processed_count=len(batch.items),
                total_count=len(batch.items),
                current_item=None,
                message=f"Validated {len(batch.items)} _needs_date items for re-entry.",
            )
        )

    now = datetime.now(UTC)
    meta = db.get_index_metadata()
    scope = guardrails.scan_scope_snapshot(mode="NEEDS_DATE_REENTRY", needs_date_paths=needs_paths)
    plan = DryRunPlan(
        plan_token=str(uuid.uuid4()),
        created_at=now,
        expires_at=now + timedelta(hours=PLAN_TTL_HOURS),
        index_version=meta.index_version,
        mode="NEEDS_DATE_REENTRY",
        source_scope=scope,
        archive_actions=[],
        review_actions=[],
        needs_date_actions=[],
        cleanup_actions=[],
        warnings=[
            PlanWarning(
                code="skeleton_reentry_pending",
                message="Full NEEDS_DATE_REENTRY Stages 2-7b activate in next M1.1 step.",
            )
        ],
    )
    db.save_dry_run_plan(plan)
    return plan


def filter_needs_date_items(db: LibraryDB, filter_criteria: NeedsDateFilter) -> NeedsDateBatch:
    """Query active NEEDS_DATE rows from staging_journal matching filter_criteria."""
    rows = db.list_staging_journal_by_states(["NEEDS_DATE"])
    matched: list[NeedsDateItem] = []
    id_set = set(filter_criteria.item_ids) if filter_criteria.item_ids else None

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
                candidate_hints={},
            )
        )

    batch_id = filter_criteria.batch_id or "filtered"
    return NeedsDateBatch(
        needs_date_batch_id=batch_id,
        filter_criteria=filter_criteria,
        items=matched,
    )
