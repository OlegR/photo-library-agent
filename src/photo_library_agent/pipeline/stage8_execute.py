"""Stage 8 Atomic StagingTxManager: DryRunPlan execution, DEC-030, DEC-037, AUD-003."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Literal

from photo_library_agent.config import RuntimeConfig, parse_timezone_spec
from photo_library_agent.contracts import (
    DryRunPlan,
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    PlannedAction,
    ProgressEvent,
    RollbackSnapshot,
    StagingJournalRecord,
    is_os_junk,
    normalize_nfc_casefold,
)
from photo_library_agent.db.store import LibraryDB, utc_now_iso
from photo_library_agent.errors import ConflictAbortError, VolumeIOError
from photo_library_agent.pipeline.crash_reconcile import (
    commit_journal_completion,
    resolved_nfc_path,
    unlink_orphan_target_if_owned,
)
from photo_library_agent.pipeline.naming import (
    is_safe_regular_file,
    resolve_staging_path,
)
from photo_library_agent.tools.exiftool_adapter import (
    ExifToolBatchAdapter,
    ExifToolCorruptedFileError,
    ExifToolSystemIOError,
    ExifToolUnsupportedTagError,
)
from photo_library_agent.tools.fs_tx import AtomicFS
from photo_library_agent.tools.magic_bytes import RAW_EXTS, VIDEO_EXTS, VIDEO_LEGACY_EXTS

_MINIMAL_XMP_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:xmp="http://ns.adobe.com/xap/1.0/"
    xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/">
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
"""


def _format_exiftool_datetime(iso_ts: str, tz_spec: str | None) -> tuple[str, str, str]:
    """Return (local_with_offset, local_naive, utc_naive) in ExifTool YYYY:MM:DD HH:MM:SS fmt."""
    dt = datetime.fromisoformat(iso_ts)
    local_dt = dt.replace(tzinfo=parse_timezone_spec(tz_spec)) if dt.tzinfo is None else dt

    offset = local_dt.utcoffset()
    if offset is None:
        offset_str = "+00:00"
    else:
        total_mins = int(offset.total_seconds() // 60)
        sign = "+" if total_mins >= 0 else "-"
        abs_mins = abs(total_mins)
        offset_str = f"{sign}{abs_mins // 60:02d}:{abs_mins % 60:02d}"

    local_naive = local_dt.strftime("%Y:%m:%d %H:%M:%S")
    local_with_offset = f"{local_naive}{offset_str}"
    utc_dt = local_dt.astimezone(parse_timezone_spec("UTC"))
    utc_naive = utc_dt.strftime("%Y:%m:%d %H:%M:%S")
    return local_with_offset, local_naive, utc_naive


def _build_exiftool_tags(action: PlannedAction) -> dict[str, str]:
    """Build ExifTool tag dictionary matching TECH_SPEC §5.3."""
    if action.resolved_timestamp is None:
        return {}
    local_with_offset, local_naive, utc_naive = _format_exiftool_datetime(
        action.resolved_timestamp, action.target_tz
    )
    ext = Path(action.current_path).suffix.lower()
    is_video = ext in VIDEO_EXTS
    is_non_mutated = ext in RAW_EXTS or ext in VIDEO_LEGACY_EXTS

    if is_non_mutated:
        return {"XMP:DateCreated": local_with_offset}

    if is_video:
        return {
            "Keys:CreationDate": local_with_offset,
            "QuickTime:CreationDate": local_with_offset,
            "XMP:DateCreated": local_with_offset,
            "QuickTime:CreateDate": utc_naive,
            "QuickTime:MediaCreateDate": utc_naive,
            "QuickTime:TrackCreateDate": utc_naive,
        }

    tags = {
        "EXIF:DateTimeOriginal": local_naive,
        "EXIF:CreateDate": local_naive,
        "XMP:DateCreated": local_with_offset,
    }
    if action.date_source == "manual_tz" and action.target_tz is not None:
        offset_only = local_with_offset[len(local_naive) :]
        tags["EXIF:OffsetTimeOriginal"] = offset_only
    return tags


class StagingTxManager:
    """Executes an approved, staleness-verified DryRunPlan atomically (Stage 8)."""

    def __init__(
        self,
        config: RuntimeConfig,
        db: LibraryDB,
        exiftool: ExifToolBatchAdapter,
    ) -> None:
        self.config = config
        self.db = db
        self.exiftool = exiftool

    def execute(
        self,
        plan: DryRunPlan,
        on_progress: Callable[[ProgressEvent], None] | None = None,
    ) -> ExecutionResult:
        """Execute Stage 8 Steps 1-6 under .agent.lock."""
        actions = plan.all_actions
        total = len(actions)

        archived_count = 0
        quarantined_count = 0
        needs_date_count = 0
        error_isolated_count = 0
        errors: list[ExecutionError] = []

        try:
            journal_rows = self._persist_pre_hash_saved(plan, actions)
            for idx, (action, row) in enumerate(zip(actions, journal_rows, strict=True), start=1):
                if on_progress is not None:
                    on_progress(
                        ProgressEvent(
                            stage="stage8_execute",
                            processed_count=idx - 1,
                            total_count=total,
                            current_item=action.current_path,
                            message=f"Executing {action.planned_action}: {action.current_path}",
                        )
                    )

                remaining_actions = actions[idx:]
                if action.requires_staged_write and action.planned_action == "ARCHIVE":
                    outcome = self._execute_staged_write(
                        plan, action, row, remaining_actions, errors
                    )
                    if outcome == "ARCHIVED":
                        archived_count += 1
                    elif outcome == "QUARANTINED":
                        quarantined_count += 1
                        error_isolated_count += 1
                else:
                    self._execute_direct_move(action, row)
                    if action.planned_action == "ARCHIVE":
                        archived_count += 1
                    elif action.planned_action == "NEEDS_DATE":
                        needs_date_count += 1
                    else:
                        quarantined_count += 1

            unlinked_junk_count = self._post_execution_cleanup(plan)
            self.db.transition_plan_status(plan.plan_token, "EXECUTING", "CONSUMED")
            self.db.checkpoint_wal("FULL")

            if on_progress is not None:
                on_progress(
                    ProgressEvent(
                        stage="stage8_execute",
                        processed_count=total,
                        total_count=total,
                        current_item=None,
                        message="Stage 8 execution completed.",
                    )
                )

            status: ExecutionStatus = (
                "PARTIAL_ERROR_ISOLATED" if error_isolated_count > 0 else "SUCCEEDED"
            )
            return ExecutionResult(
                plan_token=plan.plan_token,
                status=status,
                archived_count=archived_count,
                quarantined_count=quarantined_count,
                needs_date_count=needs_date_count,
                unlinked_junk_count=unlinked_junk_count,
                error_isolated_count=error_isolated_count,
                errors=errors,
            )
        except VolumeIOError:
            self.db.transition_plan_status(plan.plan_token, "EXECUTING", "ABORTED")
            raise
        except ConflictAbortError:
            self.db.transition_plan_status(plan.plan_token, "EXECUTING", "ABORTED")
            raise

    def _persist_pre_hash_saved(
        self, plan: DryRunPlan, actions: list[PlannedAction]
    ) -> list[StagingJournalRecord]:
        now = utc_now_iso()
        records: list[StagingJournalRecord] = []
        with self.db.transaction():
            for action in actions:
                existing = self.db.get_staging_journal(action.item_id)
                prior_state: Literal["NEEDS_DATE"] | None = None
                rollback_json = None
                created_at = now
                if plan.mode == "NEEDS_DATE_REENTRY" and (
                    existing is None or existing.execution_state != "NEEDS_DATE"
                ):
                    raise ConflictAbortError(
                        f"Item {action.item_id} is not in NEEDS_DATE state for re-entry."
                    )
                if existing is not None and existing.execution_state == "NEEDS_DATE":
                    prior_state = "NEEDS_DATE"
                    created_at = existing.created_at
                    snap = RollbackSnapshot(
                        current_path=existing.current_path,
                        xmp_source_path=existing.xmp_source_path,
                        original_xmp_sha256=existing.original_xmp_sha256,
                        resolved_timestamp=existing.resolved_timestamp,
                        date_precision=existing.date_precision,
                        date_source=existing.date_source,
                        approx_bucket=existing.approx_bucket,
                        counter_seq=existing.counter_seq,
                        pre_1995_confirmed=existing.pre_1995_confirmed,
                    )
                    rollback_json = snap.model_dump_json()

                record = StagingJournalRecord(
                    item_id=action.item_id,
                    item_type=action.item_type,
                    needs_date_batch_id=action.needs_date_batch_id,
                    source_path=action.source_path,
                    current_path=action.current_path,
                    file_size=action.file_size,
                    staged_tmp_path=None,
                    staged_xmp_tmp_path=None,
                    target_path=action.target_path,
                    xmp_source_path=action.xmp_source_path,
                    xmp_target_path=action.xmp_target_path,
                    media_target_placed=False,
                    original_inbox_folder=action.original_inbox_folder,
                    anomaly_reasons_json=json.dumps(action.anomaly_reasons, ensure_ascii=False),
                    pre_1995_confirmed=action.pre_1995_confirmed,
                    richer_exif_for_phase2=action.richer_exif_for_phase2,
                    original_sha256=action.original_sha256,
                    post_edit_sha256=None,
                    original_xmp_sha256=action.original_xmp_sha256,
                    post_edit_xmp_sha256=None,
                    pixel_hash=action.pixel_hash,
                    perceptual_hash=action.perceptual_hash,
                    width=action.width,
                    height=action.height,
                    exif_make=action.exif_make,
                    exif_model=action.exif_model,
                    exif_completeness_score=action.exif_completeness_score,
                    content_identifier=action.content_identifier,
                    original_exif_date=action.original_exif_date,
                    date_precision=action.date_precision,
                    date_source=action.date_source,
                    approx_bucket=action.approx_bucket,
                    resolved_timestamp=action.resolved_timestamp,
                    counter_seq=action.counter_seq,
                    prior_execution_state=prior_state,
                    rollback_snapshot=rollback_json,
                    execution_state="PRE_HASH_SAVED",
                    planned_action=action.planned_action,
                    plan_token=plan.plan_token,
                    created_at=created_at,
                    updated_at=now,
                )
                self.db.upsert_staging_journal(record)
                records.append(record)
        return records

    def _execute_direct_move(
        self,
        action: PlannedAction,
        row: StagingJournalRecord,
    ) -> None:
        current_path = Path(action.current_path)
        target_path = Path(action.target_path)
        xmp_source = Path(action.xmp_source_path) if action.xmp_source_path else None
        xmp_target = Path(action.xmp_target_path) if action.xmp_target_path else None

        self._move_and_commit_pair(
            row=row,
            media_src=current_path,
            media_dst=target_path,
            expected_media_hash=action.original_sha256,
            xmp_src=xmp_source,
            xmp_dst=xmp_target,
            expected_xmp_hash=action.original_xmp_sha256,
            unlink_paths=[p for p in (current_path, xmp_source) if p is not None],
        )

    def _execute_staged_write(
        self,
        plan: DryRunPlan,
        action: PlannedAction,
        row: StagingJournalRecord,
        remaining_actions: list[PlannedAction],
        errors: list[ExecutionError],
    ) -> str:
        current_path = Path(action.current_path)
        target_path = Path(action.target_path)
        xmp_source = Path(action.xmp_source_path) if action.xmp_source_path else None
        xmp_target = Path(action.xmp_target_path) if action.xmp_target_path else None
        ext = current_path.suffix.lower()
        is_non_mutated = ext in RAW_EXTS or ext in VIDEO_LEGACY_EXTS
        tags = _build_exiftool_tags(action)

        staged_tmp: Path | None = None
        staged_xmp_tmp: Path | None = None
        post_edit_sha: str | None = None
        post_edit_xmp_sha: str | None = None

        if is_non_mutated:
            staged_xmp_tmp = self.config.tmp_staging_dir / f"{action.item_id}{ext}.xmp"
            try:
                post_edit_xmp_sha = self._prepare_and_write_xmp(
                    xmp_source=xmp_source,
                    staged_xmp_tmp=staged_xmp_tmp,
                    tags=tags,
                )
            except ExifToolSystemIOError:
                AtomicFS.unlink_if_exists(staged_xmp_tmp)
                raise
            except ExifToolCorruptedFileError as exc:
                AtomicFS.unlink_if_exists(staged_xmp_tmp)
                self._isolate_corrupted_item(plan, row, remaining_actions, str(exc), errors)
                return "QUARANTINED"
        else:
            staged_tmp = self.config.tmp_staging_dir / f"{action.item_id}{ext}"
            copied_sha = AtomicFS.copy_to_staged(current_path, staged_tmp)
            if copied_sha != action.original_sha256:
                AtomicFS.unlink_if_exists(staged_tmp)
                raise ConflictAbortError(
                    f"Source changed before staged copy for {current_path} "
                    f"(expected {action.original_sha256}, got {copied_sha})."
                )
            try:
                self.exiftool.write_tags_staged(staged_tmp, tags, is_xmp=False)
                post_edit_sha = AtomicFS.sha256_file(staged_tmp)
            except ExifToolSystemIOError:
                AtomicFS.unlink_if_exists(staged_tmp)
                raise
            except ExifToolUnsupportedTagError:
                # DEC-030 fallback: keep media untouched, write/update archived <stem>.<ext>.xmp
                AtomicFS.unlink_if_exists(staged_tmp)
                staged_tmp = None
                post_edit_sha = None
                fallback_xmp_target = target_path.with_name(f"{target_path.name}.xmp")
                if fallback_xmp_target.exists() or fallback_xmp_target.is_symlink():
                    raise ConflictAbortError(
                        f"DEC-030 fallback XMP target already exists: {fallback_xmp_target}"
                    ) from None
                xmp_target = fallback_xmp_target
                staged_xmp_tmp = self.config.tmp_staging_dir / f"{action.item_id}{ext}.xmp"
                xmp_tags = _build_exiftool_tags(action)
                if "XMP:DateCreated" in xmp_tags:
                    xmp_tags = {"XMP:DateCreated": xmp_tags["XMP:DateCreated"]}
                try:
                    post_edit_xmp_sha = self._prepare_and_write_xmp(
                        xmp_source=xmp_source,
                        staged_xmp_tmp=staged_xmp_tmp,
                        tags=xmp_tags,
                    )
                except ExifToolSystemIOError:
                    AtomicFS.unlink_if_exists(staged_xmp_tmp)
                    raise
                except ExifToolCorruptedFileError as exc:
                    AtomicFS.unlink_if_exists(staged_xmp_tmp)
                    self._isolate_corrupted_item(plan, row, remaining_actions, str(exc), errors)
                    return "QUARANTINED"
            except ExifToolCorruptedFileError as exc:
                AtomicFS.unlink_if_exists(staged_tmp)
                self._isolate_corrupted_item(plan, row, remaining_actions, str(exc), errors)
                return "QUARANTINED"

        updated_row = row.model_copy(
            update={
                "staged_tmp_path": str(staged_tmp) if staged_tmp is not None else None,
                "staged_xmp_tmp_path": (
                    str(staged_xmp_tmp) if staged_xmp_tmp is not None else None
                ),
                "xmp_target_path": str(xmp_target) if xmp_target is not None else None,
                "post_edit_sha256": post_edit_sha,
                "post_edit_xmp_sha256": post_edit_xmp_sha,
                "execution_state": "STAGED_METADATA_WRITTEN",
                "updated_at": utc_now_iso(),
            }
        )
        self.db.upsert_staging_journal(updated_row)

        media_src = staged_tmp if staged_tmp is not None else current_path
        expected_media_hash = post_edit_sha or action.original_sha256
        xmp_src = staged_xmp_tmp if staged_xmp_tmp is not None else xmp_source
        expected_xmp_hash = post_edit_xmp_sha or action.original_xmp_sha256

        unlink_list = [current_path]
        if xmp_source is not None:
            unlink_list.append(xmp_source)
        if staged_tmp is not None:
            unlink_list.append(staged_tmp)
        if staged_xmp_tmp is not None:
            unlink_list.append(staged_xmp_tmp)

        self._move_and_commit_pair(
            row=updated_row,
            media_src=media_src,
            media_dst=target_path,
            expected_media_hash=expected_media_hash,
            xmp_src=xmp_src,
            xmp_dst=xmp_target,
            expected_xmp_hash=expected_xmp_hash,
            unlink_paths=unlink_list,
        )
        return "ARCHIVED"

    def _prepare_and_write_xmp(
        self,
        *,
        xmp_source: Path | None,
        staged_xmp_tmp: Path,
        tags: dict[str, str],
    ) -> str:
        if xmp_source is not None:
            if not xmp_source.is_file() or xmp_source.is_symlink():
                raise ConflictAbortError(
                    f"Planned XMP source missing prior to staged write: {xmp_source}"
                )
            AtomicFS.copy_to_staged(xmp_source, staged_xmp_tmp)
        else:
            AtomicFS.ensure_parent_dir(staged_xmp_tmp, mode=0o700)
            fd = os.open(staged_xmp_tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(_MINIMAL_XMP_TEMPLATE)
        self.exiftool.write_tags_staged(staged_xmp_tmp, tags, is_xmp=True)
        return AtomicFS.sha256_file(staged_xmp_tmp)

    def _move_and_commit_pair(
        self,
        *,
        row: StagingJournalRecord,
        media_src: Path,
        media_dst: Path,
        expected_media_hash: str,
        xmp_src: Path | None,
        xmp_dst: Path | None,
        expected_xmp_hash: str | None,
        unlink_paths: list[Path],
    ) -> None:
        if (xmp_src is None) != (xmp_dst is None):
            raise ConflictAbortError(
                f"Asymmetric XMP source/destination pairing for item {row.item_id}: "
                f"src={xmp_src}, dst={xmp_dst}"
            )
        for dst in (media_dst, xmp_dst):
            if dst is not None and (dst.exists() or dst.is_symlink()):
                raise ConflictAbortError(f"Unexpected existing destination path (DEC-037): {dst}")

        row_placed = row.model_copy(
            update={"media_target_placed": True, "updated_at": utc_now_iso()}
        )
        self.db.upsert_staging_journal(row_placed)

        exdev_media_partial: Path | None = None
        try:
            exdev_media_partial = AtomicFS.link_no_overwrite(
                media_src, media_dst, keep_exdev_partial=True
            )
        except FileExistsError as exc:
            self.db.upsert_staging_journal(
                row_placed.model_copy(
                    update={"media_target_placed": False, "updated_at": utc_now_iso()}
                )
            )
            raise ConflictAbortError(
                f"Unexpected FileExistsError on media target (DEC-037): {media_dst}"
            ) from exc

        exdev_xmp_partial: Path | None = None
        if xmp_dst is not None and xmp_src is not None:
            try:
                exdev_xmp_partial = AtomicFS.link_no_overwrite(
                    xmp_src, xmp_dst, keep_exdev_partial=True
                )
            except FileExistsError as exc:
                unlink_orphan_target_if_owned(media_dst, media_src, expected_media_hash)
                if exdev_media_partial is not None:
                    AtomicFS.unlink_if_exists(exdev_media_partial)
                self.db.upsert_staging_journal(
                    row_placed.model_copy(
                        update={"media_target_placed": False, "updated_at": utc_now_iso()}
                    )
                )
                raise ConflictAbortError(
                    f"Unexpected FileExistsError on XMP target (DEC-037): {xmp_dst}"
                ) from exc

        if AtomicFS.sha256_file(media_dst) != expected_media_hash:
            raise VolumeIOError(f"Post-move SHA-256 verification failed for {media_dst}")
        if (
            xmp_dst is not None
            and expected_xmp_hash is not None
            and AtomicFS.sha256_file(xmp_dst) != expected_xmp_hash
        ):
            raise VolumeIOError(f"Post-move SHA-256 verification failed for {xmp_dst}")

        dst_res = resolved_nfc_path(media_dst)
        xmp_dst_res = resolved_nfc_path(xmp_dst) if xmp_dst is not None else None
        for old_path in [*unlink_paths, exdev_media_partial, exdev_xmp_partial]:
            if old_path is None:
                continue
            old_res = resolved_nfc_path(old_path)
            if old_res != dst_res and old_res != xmp_dst_res:
                AtomicFS.unlink_if_exists(old_path)

        commit_journal_completion(
            db=self.db,
            row=row_placed,
            archive_root=self.config.resolved_archive_root,
            target_path=media_dst,
            xmp_target_path=xmp_dst,
            expected_media_hash=expected_media_hash,
            expected_xmp_hash=expected_xmp_hash,
        )

    def _isolate_corrupted_item(
        self,
        plan: DryRunPlan,
        row: StagingJournalRecord,
        remaining_actions: list[PlannedAction],
        error_msg: str,
        errors: list[ExecutionError],
    ) -> None:
        """AUD-003 single-file _review/corrupted/ isolation."""
        corrupted_dir = self.config.review_bucket_dir("corrupted")
        reserved_keys = {
            normalize_nfc_casefold(str(Path(p).resolve(strict=False)))
            for p in self.db.list_active_planned_targets(exclude_plan_token=plan.plan_token)
        }
        # Also reserve remaining unexecuted targets from THIS plan so archive isolation
        # cannot collide with a subsequent review_actions item (AUD-003).
        for rem in remaining_actions:
            reserved_keys.add(
                normalize_nfc_casefold(str(Path(rem.target_path).resolve(strict=False)))
            )
            if rem.xmp_target_path is not None:
                reserved_keys.add(
                    normalize_nfc_casefold(str(Path(rem.xmp_target_path).resolve(strict=False)))
                )

        current_path = Path(row.current_path)
        corr_media = resolve_staging_path(
            corrupted_dir, current_path.name, row.original_sha256, reserved_keys
        )
        xmp_src = Path(row.xmp_source_path) if row.xmp_source_path else None
        corr_xmp: Path | None = None
        if xmp_src is not None and xmp_src.is_file() and not xmp_src.is_symlink():
            corr_xmp = resolve_staging_path(
                corrupted_dir,
                f"{corr_media.name}.xmp",
                row.original_xmp_sha256 or row.original_sha256,
                reserved_keys,
            )

        updated = row.model_copy(
            update={
                "target_path": str(corr_media),
                "xmp_target_path": str(corr_xmp) if corr_xmp is not None else None,
                "planned_action": "QUARANTINE",
                "media_target_placed": True,
                "staged_tmp_path": None,
                "staged_xmp_tmp_path": None,
                "updated_at": utc_now_iso(),
            }
        )
        self.db.upsert_staging_journal(updated)

        exdev_corr_partial: Path | None = None
        try:
            exdev_corr_partial = AtomicFS.link_no_overwrite(
                current_path, corr_media, keep_exdev_partial=True
            )
        except FileExistsError as exc:
            self.db.upsert_staging_journal(
                updated.model_copy(
                    update={"media_target_placed": False, "updated_at": utc_now_iso()}
                )
            )
            raise ConflictAbortError(
                f"Unexpected FileExistsError isolating corrupted file (DEC-037): {corr_media}"
            ) from exc

        exdev_xmp_partial: Path | None = None
        if corr_xmp is not None and xmp_src is not None:
            try:
                exdev_xmp_partial = AtomicFS.link_no_overwrite(
                    xmp_src, corr_xmp, keep_exdev_partial=True
                )
            except FileExistsError as exc:
                unlink_orphan_target_if_owned(corr_media, current_path, row.original_sha256)
                if exdev_corr_partial is not None:
                    AtomicFS.unlink_if_exists(exdev_corr_partial)
                self.db.upsert_staging_journal(
                    updated.model_copy(
                        update={"media_target_placed": False, "updated_at": utc_now_iso()}
                    )
                )
                raise ConflictAbortError(
                    f"Unexpected FileExistsError isolating corrupted XMP (DEC-037): {corr_xmp}"
                ) from exc

        if AtomicFS.sha256_file(corr_media) != row.original_sha256:
            raise VolumeIOError(f"Corrupt quarantine hash check failed: {corr_media}")
        if (
            corr_xmp is not None
            and row.original_xmp_sha256 is not None
            and AtomicFS.sha256_file(corr_xmp) != row.original_xmp_sha256
        ):
            raise VolumeIOError(f"Corrupt XMP quarantine hash check failed: {corr_xmp}")

        # AUD-003: unlink sources BEFORE committing QUARANTINED
        for p in (current_path, xmp_src, exdev_corr_partial, exdev_xmp_partial):
            if p is not None:
                AtomicFS.unlink_if_exists(p)

        commit_journal_completion(
            db=self.db,
            row=updated,
            archive_root=self.config.resolved_archive_root,
            target_path=corr_media,
            xmp_target_path=corr_xmp,
            expected_media_hash=row.original_sha256,
            expected_xmp_hash=row.original_xmp_sha256,
        )
        errors.append(
            ExecutionError(
                item_id=row.item_id,
                path=row.current_path,
                code="file_corrupted",
                message=error_msg,
            )
        )

    def _post_execution_cleanup(self, plan: DryRunPlan) -> int:
        if plan.mode != "INBOX":
            return 0
        removed = 0
        inbox = self.config.inbox_dir
        for cleanup in plan.cleanup_actions:
            p = Path(cleanup.path)
            if (
                cleanup.kind == "os_junk"
                and is_os_junk(p.name)
                and is_safe_regular_file(p, inbox)
                and AtomicFS.unlink_if_exists(p)
            ):
                removed += 1
        AtomicFS.cleanup_empty_dirs(inbox)
        return removed
