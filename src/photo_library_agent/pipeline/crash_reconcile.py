"""Crash-Reconcile First state machine (Steps 0-3) and shared journal commit/rollback ops."""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path
from typing import cast

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    ArchiveItemRecord,
    MediaType,
    ReconcileReport,
    RollbackSnapshot,
    StagingJournalRecord,
)
from photo_library_agent.db.store import LibraryDB, utc_now_iso
from photo_library_agent.errors import ConflictAbortError
from photo_library_agent.pipeline.naming import is_within_dir
from photo_library_agent.tools.fs_tx import AtomicFS
from photo_library_agent.tools.magic_bytes import VIDEO_EXTS


def unlink_orphan_target_if_owned(
    target_path: Path,
    source_for_target: Path,
    expected_hash: str,
) -> bool:
    """Unlink orphan target_path placed by aborted tx without touching external files."""
    if not target_path.is_file():
        return False
    if AtomicFS.sha256_file(target_path) != expected_hash:
        return False
    if source_for_target.exists():
        src_stat = source_for_target.stat()
        tgt_stat = target_path.stat()
        if src_stat.st_dev == tgt_stat.st_dev and src_stat.st_ino != tgt_stat.st_ino:
            return False
    return AtomicFS.unlink_if_exists(target_path)


def rollback_journal_row(db: LibraryDB, row: StagingJournalRecord) -> None:
    """Restore pre-plan NEEDS_DATE state from rollback_snapshot or delete INBOX row."""
    if row.prior_execution_state == "NEEDS_DATE" and row.rollback_snapshot:
        snap = RollbackSnapshot.model_validate_json(row.rollback_snapshot)
        restored = row.model_copy(
            update={
                "current_path": snap.current_path,
                "xmp_source_path": snap.xmp_source_path,
                "original_xmp_sha256": snap.original_xmp_sha256,
                "post_edit_sha256": None,
                "post_edit_xmp_sha256": None,
                "staged_tmp_path": None,
                "staged_xmp_tmp_path": None,
                "target_path": None,
                "xmp_target_path": None,
                "media_target_placed": False,
                "resolved_timestamp": snap.resolved_timestamp,
                "date_precision": snap.date_precision,
                "date_source": snap.date_source,
                "approx_bucket": snap.approx_bucket,
                "counter_seq": snap.counter_seq,
                "pre_1995_confirmed": snap.pre_1995_confirmed,
                "prior_execution_state": None,
                "rollback_snapshot": None,
                "execution_state": "NEEDS_DATE",
                "planned_action": None,
                "plan_token": None,
                "updated_at": utc_now_iso(),
            }
        )
        db.upsert_staging_journal(restored)
        return
    db.delete_staging_journal_row(row.item_id)


def commit_journal_completion(
    db: LibraryDB,
    row: StagingJournalRecord,
    archive_root: Path,
    target_path: Path,
    xmp_target_path: Path | None,
    expected_media_hash: str,
    expected_xmp_hash: str | None,
) -> None:
    """Atomically commit ARCHIVED (with archive_items/cursors), QUARANTINED, or NEEDS_DATE."""
    now = utc_now_iso()
    with db.transaction():
        if row.planned_action == "ARCHIVE":
            rel_posix = unicodedata.normalize(
                "NFC",
                target_path.resolve(strict=False)
                .relative_to(archive_root.resolve(strict=False))
                .as_posix(),
            )
            ext = target_path.suffix.lower()
            media_type: MediaType = "video" if ext in VIDEO_EXTS else "photo"
            st = target_path.stat()
            xmp_in_archive = xmp_target_path is not None and is_within_dir(
                xmp_target_path, archive_root
            )
            archive_xmp_sha = expected_xmp_hash if xmp_in_archive else None

            archive_item = ArchiveItemRecord(
                path=rel_posix,
                media_type=media_type,
                format_ext=ext,
                size=st.st_size,
                mtime=st.st_mtime_ns,
                width=row.width,
                height=row.height,
                original_sha256=row.original_sha256,
                post_edit_sha256=row.post_edit_sha256,
                xmp_sha256=archive_xmp_sha,
                pixel_hash=row.pixel_hash,
                perceptual_hash=row.perceptual_hash,
                exif_make=row.exif_make,
                exif_model=row.exif_model,
                exif_completeness_score=row.exif_completeness_score,
                content_identifier=row.content_identifier,
                original_exif_date=row.original_exif_date,
                date_precision=row.date_precision or "exact",
                date_source=row.date_source or "archive_path",
                approx_bucket=row.approx_bucket,
                resolved_timestamp=row.resolved_timestamp,
                counter_seq=row.counter_seq,
                is_unreadable=False,
                error_note=None,
                updated_at=now,
            )
            db.upsert_archive_item(archive_item)

            if (
                row.date_precision in {"month_approx", "year_approx"}
                and row.counter_seq is not None
                and row.resolved_timestamp is not None
            ):
                ts_date_part = row.resolved_timestamp[:10]
                ts_time_part = (
                    row.resolved_timestamp[11:19]
                    if len(row.resolved_timestamp) >= 19
                    else "09:00:00"
                )
                folder_key = (
                    ts_date_part[:7] if row.date_precision == "month_approx" else ts_date_part[:4]
                )
                db.upsert_folder_cursor_monotonic(
                    folder_key=folder_key,
                    anchor_date=ts_date_part,
                    anchor_time=ts_time_part,
                    max_counter_seq=row.counter_seq,
                )

            db.increment_index_version(last_scan_at=now)
            next_state = "ARCHIVED"
        elif row.planned_action == "NEEDS_DATE":
            next_state = "NEEDS_DATE"
        else:
            next_state = "QUARANTINED"

        completed = row.model_copy(
            update={
                "current_path": str(target_path),
                "xmp_source_path": str(xmp_target_path) if xmp_target_path is not None else None,
                "staged_tmp_path": None,
                "staged_xmp_tmp_path": None,
                "target_path": None,
                "xmp_target_path": None,
                "media_target_placed": False,
                "post_edit_sha256": (
                    expected_media_hash if row.post_edit_sha256 is not None else None
                ),
                "post_edit_xmp_sha256": (
                    expected_xmp_hash if row.post_edit_xmp_sha256 is not None else None
                ),
                "prior_execution_state": None,
                "rollback_snapshot": None,
                "execution_state": next_state,
                "updated_at": now,
            }
        )
        db.upsert_staging_journal(completed)


class CrashReconcileService:
    """Executes Crash-Reconcile First (Steps 0-3) before any scan, plan, or execution."""

    def __init__(self, config: RuntimeConfig, db: LibraryDB) -> None:
        self.config = config
        self.db = db

    def reconcile_all(self) -> ReconcileReport:
        """Execute Steps 0-3 in strict order under .agent.lock."""
        pruned_planned = self.db.delete_staging_journal_by_states(["PLANNED"])
        reconciled_staged = 0
        reconciled_pre_hash = 0
        rolled_back = 0
        conflicts: list[str] = []

        for row in self.db.list_staging_journal_by_states(["STAGED_METADATA_WRITTEN"]):
            outcome = self._reconcile_staged_row(row, conflicts)
            if outcome == "completed":
                reconciled_staged += 1
            elif outcome == "rolled_back":
                rolled_back += 1

        for row in self.db.list_staging_journal_by_states(["PRE_HASH_SAVED"]):
            outcome = self._reconcile_pre_hash_row(row, conflicts)
            if outcome == "completed":
                reconciled_pre_hash += 1
            elif outcome == "rolled_back":
                rolled_back += 1

        cleaned_tmp, cleaned_partial = self._cleanup_orphan_temps()

        aborted_executing = 0
        for plan_rec in self.db.list_plans_by_status("EXECUTING"):
            if self.db.transition_plan_status(plan_rec.plan_token, "EXECUTING", "ABORTED"):
                aborted_executing += 1

        return ReconcileReport(
            pruned_planned_count=pruned_planned,
            aborted_executing_plans=aborted_executing,
            reconciled_staged_count=reconciled_staged,
            reconciled_pre_hash_count=reconciled_pre_hash,
            rolled_back_count=rolled_back,
            cleaned_tmp_count=cleaned_tmp,
            cleaned_partial_count=cleaned_partial,
            conflicts=conflicts,
        )

    def _sources_intact(self, row: StagingJournalRecord) -> bool:
        current_path = Path(row.current_path)
        if not current_path.is_file():
            return False
        if AtomicFS.sha256_file(current_path) != row.original_sha256:
            return False
        if row.xmp_source_path is not None:
            xmp_path = Path(row.xmp_source_path)
            if not xmp_path.is_file() or row.original_xmp_sha256 is None:
                return False
            if AtomicFS.sha256_file(xmp_path) != row.original_xmp_sha256:
                return False
        return True

    def _reconcile_staged_row(self, row: StagingJournalRecord, conflicts: list[str]) -> str:
        if row.target_path is None:
            msg = f"STAGED_METADATA_WRITTEN row {row.item_id} missing target_path."
            conflicts.append(msg)
            raise ConflictAbortError(msg)

        target_path = Path(row.target_path)
        xmp_target_path = Path(row.xmp_target_path) if row.xmp_target_path else None
        current_path = Path(row.current_path)
        xmp_source_path = Path(row.xmp_source_path) if row.xmp_source_path else None
        staged_tmp = Path(row.staged_tmp_path) if row.staged_tmp_path else None
        staged_xmp_tmp = Path(row.staged_xmp_tmp_path) if row.staged_xmp_tmp_path else None

        expected_media_hash = row.post_edit_sha256 or row.original_sha256
        expected_xmp_hash = row.post_edit_xmp_sha256 or row.original_xmp_sha256

        target_exists = target_path.exists()
        target_ok = target_exists and AtomicFS.sha256_file(target_path) == expected_media_hash
        xmp_exists = xmp_target_path is not None and xmp_target_path.exists()
        xmp_ok = (xmp_target_path is None) or (
            xmp_exists
            and expected_xmp_hash is not None
            and AtomicFS.sha256_file(xmp_target_path) == expected_xmp_hash
        )

        # 1a: Destination mismatch branch (AUD-002)
        if (target_exists and not target_ok) or (xmp_exists and not xmp_ok):
            return self._handle_mismatch_rollback(
                row=row,
                target_path=target_path,
                target_ok=target_ok,
                source_for_target=staged_tmp or current_path,
                expected_media_hash=expected_media_hash,
                staged_tmp=staged_tmp,
                staged_xmp_tmp=staged_xmp_tmp,
                conflicts=conflicts,
            )

        # 1b: Complete missing destination moves (media FIRST, .xmp SECOND)
        media_source = staged_tmp if (staged_tmp and staged_tmp.is_file()) else current_path
        if not target_exists:
            if (
                not media_source.is_file()
                or AtomicFS.sha256_file(media_source) != expected_media_hash
            ):
                msg = (
                    f"Missing or altered media source during STAGED recovery for {row.item_id}: "
                    f"{media_source}"
                )
                conflicts.append(msg)
                raise ConflictAbortError(msg)
            try:
                AtomicFS.link_no_overwrite(media_source, target_path)
            except FileExistsError as exc:
                if self._sources_intact(row):
                    AtomicFS.unlink_if_exists(staged_tmp) if staged_tmp else None
                    AtomicFS.unlink_if_exists(staged_xmp_tmp) if staged_xmp_tmp else None
                    rollback_journal_row(self.db, row)
                    return "rolled_back"
                msg = f"Destination collision with missing source for {row.item_id}: {exc}"
                conflicts.append(msg)
                raise ConflictAbortError(msg) from exc
            if AtomicFS.sha256_file(target_path) != expected_media_hash:
                msg = f"Target hash mismatch after recovery move: {target_path}"
                conflicts.append(msg)
                raise ConflictAbortError(msg)
            self.db.upsert_staging_journal(
                row.model_copy(update={"media_target_placed": True, "updated_at": utc_now_iso()})
            )
            row = row.model_copy(update={"media_target_placed": True})

        if xmp_target_path is not None and not xmp_exists:
            xmp_source = (
                staged_xmp_tmp if (staged_xmp_tmp and staged_xmp_tmp.is_file()) else xmp_source_path
            )
            if (
                xmp_source is None
                or not xmp_source.is_file()
                or expected_xmp_hash is None
                or AtomicFS.sha256_file(xmp_source) != expected_xmp_hash
            ):
                msg = f"Missing or altered XMP source during STAGED recovery for {row.item_id}"
                conflicts.append(msg)
                raise ConflictAbortError(msg)
            try:
                AtomicFS.link_no_overwrite(xmp_source, xmp_target_path)
            except FileExistsError as exc:
                if self._sources_intact(row):
                    if row.media_target_placed:
                        unlink_orphan_target_if_owned(
                            target_path, media_source, expected_media_hash
                        )
                    if staged_tmp is not None:
                        AtomicFS.unlink_if_exists(staged_tmp)
                    if staged_xmp_tmp is not None:
                        AtomicFS.unlink_if_exists(staged_xmp_tmp)
                    rollback_journal_row(self.db, row)
                    return "rolled_back"
                msg = f"XMP destination collision with altered source for {row.item_id}: {exc}"
                conflicts.append(msg)
                raise ConflictAbortError(msg) from exc
            if AtomicFS.sha256_file(xmp_target_path) != expected_xmp_hash:
                msg = f"XMP target hash mismatch after recovery move: {xmp_target_path}"
                conflicts.append(msg)
                raise ConflictAbortError(msg)

        # Unlink remaining sources and staged artifacts strictly after BOTH targets exist & verify
        if current_path != target_path:
            AtomicFS.unlink_if_exists(current_path)
        if xmp_source_path is not None and xmp_source_path != xmp_target_path:
            AtomicFS.unlink_if_exists(xmp_source_path)
        if staged_tmp is not None and staged_tmp != target_path:
            AtomicFS.unlink_if_exists(staged_tmp)
        if staged_xmp_tmp is not None and staged_xmp_tmp != xmp_target_path:
            AtomicFS.unlink_if_exists(staged_xmp_tmp)

        commit_journal_completion(
            db=self.db,
            row=row,
            archive_root=self.config.resolved_archive_root,
            target_path=target_path,
            xmp_target_path=xmp_target_path,
            expected_media_hash=expected_media_hash,
            expected_xmp_hash=expected_xmp_hash,
        )
        return "completed"

    def _reconcile_pre_hash_row(self, row: StagingJournalRecord, conflicts: list[str]) -> str:
        if row.target_path is None:
            rollback_journal_row(self.db, row)
            return "rolled_back"

        target_path = Path(row.target_path)
        xmp_target_path = Path(row.xmp_target_path) if row.xmp_target_path else None
        current_path = Path(row.current_path)
        xmp_source_path = Path(row.xmp_source_path) if row.xmp_source_path else None

        expected_media_hash = row.original_sha256
        expected_xmp_hash = row.original_xmp_sha256

        target_exists = target_path.exists()
        target_ok = target_exists and AtomicFS.sha256_file(target_path) == expected_media_hash
        xmp_exists = xmp_target_path is not None and xmp_target_path.exists()
        xmp_ok = (xmp_target_path is None) or (
            xmp_exists
            and expected_xmp_hash is not None
            and AtomicFS.sha256_file(xmp_target_path) == expected_xmp_hash
        )

        # Mismatched destination hash branch (AUD-002)
        if (target_exists and not target_ok) or (xmp_exists and not xmp_ok):
            return self._handle_mismatch_rollback(
                row=row,
                target_path=target_path,
                target_ok=target_ok,
                source_for_target=current_path,
                expected_media_hash=expected_media_hash,
                staged_tmp=None,
                staged_xmp_tmp=None,
                conflicts=conflicts,
            )

        if target_exists and target_ok:
            if xmp_target_path is not None and not xmp_exists:
                if (
                    xmp_source_path is None
                    or not xmp_source_path.is_file()
                    or expected_xmp_hash is None
                    or AtomicFS.sha256_file(xmp_source_path) != expected_xmp_hash
                ):
                    msg = f"Missing/altered XMP source during PRE_HASH recovery for {row.item_id}"
                    conflicts.append(msg)
                    raise ConflictAbortError(msg)
                try:
                    AtomicFS.link_no_overwrite(xmp_source_path, xmp_target_path)
                except FileExistsError as exc:
                    if self._sources_intact(row):
                        if row.media_target_placed:
                            unlink_orphan_target_if_owned(
                                target_path, current_path, expected_media_hash
                            )
                        rollback_journal_row(self.db, row)
                        return "rolled_back"
                    msg = f"XMP collision with altered source for {row.item_id}: {exc}"
                    conflicts.append(msg)
                    raise ConflictAbortError(msg) from exc
                if AtomicFS.sha256_file(xmp_target_path) != expected_xmp_hash:
                    msg = f"XMP target hash mismatch during PRE_HASH recovery: {xmp_target_path}"
                    conflicts.append(msg)
                    raise ConflictAbortError(msg)

            if current_path != target_path:
                AtomicFS.unlink_if_exists(current_path)
            if xmp_source_path is not None and xmp_source_path != xmp_target_path:
                AtomicFS.unlink_if_exists(xmp_source_path)

            commit_journal_completion(
                db=self.db,
                row=row,
                archive_root=self.config.resolved_archive_root,
                target_path=target_path,
                xmp_target_path=xmp_target_path,
                expected_media_hash=expected_media_hash,
                expected_xmp_hash=expected_xmp_hash,
            )
            return "completed"

        # target_path does NOT exist yet -> clean rollback
        if xmp_target_path is not None and xmp_exists and xmp_ok and xmp_source_path is not None:
            if not xmp_source_path.exists():
                AtomicFS.move_no_overwrite(xmp_target_path, xmp_source_path)
            elif AtomicFS.sha256_file(xmp_source_path) == expected_xmp_hash:
                AtomicFS.unlink_if_exists(xmp_target_path)

        rollback_journal_row(self.db, row)
        return "rolled_back"

    def _handle_mismatch_rollback(
        self,
        *,
        row: StagingJournalRecord,
        target_path: Path,
        target_ok: bool,
        source_for_target: Path,
        expected_media_hash: str,
        staged_tmp: Path | None,
        staged_xmp_tmp: Path | None,
        conflicts: list[str],
    ) -> str:
        if not self._sources_intact(row):
            msg = (
                f"Destination hash mismatch and intact source missing/altered for "
                f"item {row.item_id} (target={target_path})."
            )
            conflicts.append(msg)
            raise ConflictAbortError(msg)

        if row.media_target_placed and target_ok:
            unlink_orphan_target_if_owned(target_path, source_for_target, expected_media_hash)
        if staged_tmp is not None:
            AtomicFS.unlink_if_exists(staged_tmp)
        if staged_xmp_tmp is not None:
            AtomicFS.unlink_if_exists(staged_xmp_tmp)

        rollback_journal_row(self.db, row)
        return "rolled_back"

    def _cleanup_orphan_temps(self) -> tuple[int, int]:
        cleaned_tmp = 0
        cleaned_partial = 0

        referenced = {
            str(Path(p).resolve(strict=False)) for p in self.db.list_all_referenced_staged_paths()
        }
        tmp_dir = self.config.tmp_staging_dir
        if tmp_dir.exists():
            for root, _dirs, files in os.walk(tmp_dir):
                root_p = Path(root)
                for name in files:
                    fp = root_p / name
                    resolved = str(fp.resolve(strict=False))
                    if resolved not in referenced and AtomicFS.unlink_if_exists(fp):
                        cleaned_tmp += 1

        for scan_root in (self.config.resolved_staging_root, self.config.resolved_archive_root):
            if not scan_root.exists():
                continue
            for root, _dirs, files in os.walk(scan_root):
                root_p = Path(root)
                for name in files:
                    if (
                        name.startswith(".__agent_")
                        and name.endswith(".partial")
                        and AtomicFS.unlink_if_exists(root_p / name)
                    ):
                        cleaned_partial += 1

        return cleaned_tmp, cleaned_partial


def ensure_cast_media_type(value: str) -> MediaType:
    return cast(MediaType, value)
