"""Crash-Reconcile First state machine (Steps 0-3) and shared journal commit/rollback ops."""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from datetime import datetime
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
from photo_library_agent.errors import ConflictAbortError, PolicyError
from photo_library_agent.guardrails.policy import GuardrailsPolicy
from photo_library_agent.pipeline.naming import is_within_dir
from photo_library_agent.tools.fs_tx import AtomicFS
from photo_library_agent.tools.magic_bytes import VIDEO_EXTS

_AGENT_PARTIAL_RE = re.compile(r"^\.__agent_[0-9a-f]{32}\.partial$")
_SAFE_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def resolved_nfc_path(path: Path) -> Path:
    """Return resolved Path normalized to Unicode NFC for safe destination/source equality."""
    return Path(unicodedata.normalize("NFC", str(path.resolve(strict=False))))


def unlink_orphan_target_if_owned(
    target_path: Path,
    source_for_target: Path,
    expected_hash: str,
) -> bool:
    """Unlink orphan target_path ONLY with cryptographic hash + exact inode ownership proof.

    Same-volume moves prove ownership via (st_dev, st_ino) == source_for_target; cross-volume
    (EXDEV) moves prove ownership via an in-flight .__agent_<32hex>.partial witness sharing
    (st_dev, st_ino) inside target_path.parent. Never unlinks unowned pre-existing files.
    """
    try:
        tgt_lst = target_path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(tgt_lst.st_mode) or not stat.S_ISREG(tgt_lst.st_mode):
        return False
    if AtomicFS.sha256_file(target_path) != expected_hash:
        return False

    owned = False
    try:
        src_lst = source_for_target.lstat()
        if src_lst.st_dev == tgt_lst.st_dev and src_lst.st_ino == tgt_lst.st_ino:
            owned = True
    except OSError:
        pass

    if not owned and target_path.parent.exists():
        try:
            with os.scandir(target_path.parent) as entries:
                for entry in entries:
                    if not _AGENT_PARTIAL_RE.match(entry.name):
                        continue
                    try:
                        p_lst = Path(entry.path).lstat()
                    except OSError:
                        continue
                    if (
                        stat.S_ISREG(p_lst.st_mode)
                        and p_lst.st_dev == tgt_lst.st_dev
                        and p_lst.st_ino == tgt_lst.st_ino
                    ):
                        owned = True
                        break
        except OSError:
            pass

    if not owned:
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
            st = target_path.lstat()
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
                parsed_dt = datetime.fromisoformat(row.resolved_timestamp)
                ts_date_part = parsed_dt.strftime("%Y-%m-%d")
                ts_time_part = parsed_dt.strftime("%H:%M:%S")
                folder_key = (
                    parsed_dt.strftime("%Y-%m")
                    if row.date_precision == "month_approx"
                    else parsed_dt.strftime("%Y")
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

    def _validate_row_sandbox(self, row: StagingJournalRecord, conflicts: list[str]) -> None:
        staging_root = self.config.resolved_staging_root
        archive_root = self.config.resolved_archive_root
        try:
            if not _SAFE_ITEM_ID_RE.match(row.item_id):
                raise PolicyError(f"Unsafe item_id in staging_journal: {row.item_id!r}")
            GuardrailsPolicy.assert_within_sandbox(Path(row.current_path), staging_root)
            if row.xmp_source_path is not None:
                GuardrailsPolicy.assert_within_sandbox(Path(row.xmp_source_path), staging_root)
            if row.staged_tmp_path is not None:
                GuardrailsPolicy.assert_within_sandbox(
                    Path(row.staged_tmp_path), self.config.tmp_staging_dir
                )
            if row.staged_xmp_tmp_path is not None:
                GuardrailsPolicy.assert_within_sandbox(
                    Path(row.staged_xmp_tmp_path), self.config.tmp_staging_dir
                )
            if row.target_path is not None:
                tp = Path(row.target_path)
                if not (
                    tp.resolve(strict=False).is_relative_to(archive_root)
                    or tp.resolve(strict=False).is_relative_to(staging_root)
                ):
                    raise PolicyError(f"Journal target_path escapes roots: {tp}")
            if row.xmp_target_path is not None:
                xtp = Path(row.xmp_target_path)
                if not (
                    xtp.resolve(strict=False).is_relative_to(archive_root)
                    or xtp.resolve(strict=False).is_relative_to(staging_root)
                ):
                    raise PolicyError(f"Journal xmp_target_path escapes roots: {xtp}")
        except PolicyError as exc:
            conflicts.append(str(exc))
            raise ConflictAbortError(str(exc)) from exc

    def _sources_intact(self, row: StagingJournalRecord) -> bool:
        current_path = Path(row.current_path)
        if current_path.is_symlink() or not current_path.is_file():
            return False
        if AtomicFS.sha256_file(current_path) != row.original_sha256:
            return False
        if row.xmp_source_path is not None:
            xmp_path = Path(row.xmp_source_path)
            if xmp_path.is_symlink() or not xmp_path.is_file() or row.original_xmp_sha256 is None:
                return False
            if AtomicFS.sha256_file(xmp_path) != row.original_xmp_sha256:
                return False
        return True

    def _check_destinations(
        self,
        *,
        target_path: Path,
        xmp_target_path: Path | None,
        expected_media_hash: str,
        expected_xmp_hash: str | None,
    ) -> tuple[bool, bool, bool, bool]:
        target_exists = target_path.exists() or target_path.is_symlink()
        target_ok = (
            target_exists
            and not target_path.is_symlink()
            and target_path.is_file()
            and AtomicFS.sha256_file(target_path) == expected_media_hash
        )
        xmp_exists = xmp_target_path is not None and (
            xmp_target_path.exists() or xmp_target_path.is_symlink()
        )
        xmp_ok = (xmp_target_path is None) or (
            xmp_exists
            and not xmp_target_path.is_symlink()
            and xmp_target_path.is_file()
            and expected_xmp_hash is not None
            and AtomicFS.sha256_file(xmp_target_path) == expected_xmp_hash
        )
        return target_exists, target_ok, xmp_exists, xmp_ok

    def _unlink_sources_and_staged(
        self,
        *,
        current_path: Path,
        xmp_source_path: Path | None,
        staged_tmp: Path | None,
        staged_xmp_tmp: Path | None,
        target_path: Path,
        xmp_target_path: Path | None,
    ) -> None:
        tgt_res = resolved_nfc_path(target_path)
        xmp_tgt_res = resolved_nfc_path(xmp_target_path) if xmp_target_path is not None else None
        for p in (current_path, xmp_source_path, staged_tmp, staged_xmp_tmp):
            if p is None:
                continue
            p_res = resolved_nfc_path(p)
            if p_res != tgt_res and p_res != xmp_tgt_res:
                AtomicFS.unlink_if_exists(p)

    def _reconcile_staged_row(self, row: StagingJournalRecord, conflicts: list[str]) -> str:
        self._validate_row_sandbox(row, conflicts)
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

        target_exists, target_ok, xmp_exists, xmp_ok = self._check_destinations(
            target_path=target_path,
            xmp_target_path=xmp_target_path,
            expected_media_hash=expected_media_hash,
            expected_xmp_hash=expected_xmp_hash,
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

            row_placed = row.model_copy(
                update={"media_target_placed": True, "updated_at": utc_now_iso()}
            )
            self.db.upsert_staging_journal(row_placed)
            try:
                AtomicFS.link_no_overwrite(media_source, target_path)
            except FileExistsError as exc:
                self.db.upsert_staging_journal(
                    row_placed.model_copy(
                        update={"media_target_placed": False, "updated_at": utc_now_iso()}
                    )
                )
                if self._sources_intact(row):
                    if staged_tmp is not None:
                        AtomicFS.unlink_if_exists(staged_tmp)
                    if staged_xmp_tmp is not None:
                        AtomicFS.unlink_if_exists(staged_xmp_tmp)
                    rollback_journal_row(self.db, row)
                    return "rolled_back"
                msg = f"Destination collision with missing source for {row.item_id}: {exc}"
                conflicts.append(msg)
                raise ConflictAbortError(msg) from exc
            if AtomicFS.sha256_file(target_path) != expected_media_hash:
                msg = f"Target hash mismatch after recovery move: {target_path}"
                conflicts.append(msg)
                raise ConflictAbortError(msg)
            row = row_placed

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

        self._unlink_sources_and_staged(
            current_path=current_path,
            xmp_source_path=xmp_source_path,
            staged_tmp=staged_tmp,
            staged_xmp_tmp=staged_xmp_tmp,
            target_path=target_path,
            xmp_target_path=xmp_target_path,
        )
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
        self._validate_row_sandbox(row, conflicts)
        if row.target_path is None:
            rollback_journal_row(self.db, row)
            return "rolled_back"

        target_path = Path(row.target_path)
        xmp_target_path = Path(row.xmp_target_path) if row.xmp_target_path else None
        current_path = Path(row.current_path)
        xmp_source_path = Path(row.xmp_source_path) if row.xmp_source_path else None

        expected_media_hash = row.original_sha256
        expected_xmp_hash = row.original_xmp_sha256

        target_exists, target_ok, xmp_exists, xmp_ok = self._check_destinations(
            target_path=target_path,
            xmp_target_path=xmp_target_path,
            expected_media_hash=expected_media_hash,
            expected_xmp_hash=expected_xmp_hash,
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

            self._unlink_sources_and_staged(
                current_path=current_path,
                xmp_source_path=xmp_source_path,
                staged_tmp=None,
                staged_xmp_tmp=None,
                target_path=target_path,
                xmp_target_path=xmp_target_path,
            )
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
                unlink_orphan_target_if_owned(
                    xmp_target_path, xmp_source_path, expected_xmp_hash or ""
                )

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
            str(resolved_nfc_path(Path(p))) for p in self.db.list_all_referenced_staged_paths()
        }
        tmp_dir = self.config.tmp_staging_dir
        if tmp_dir.exists():
            for root, _dirs, files in os.walk(tmp_dir, followlinks=False):
                root_p = Path(root)
                for name in files:
                    fp = root_p / name
                    if fp.is_symlink():
                        continue
                    resolved = str(resolved_nfc_path(fp))
                    if resolved not in referenced and AtomicFS.unlink_if_exists(fp):
                        cleaned_tmp += 1

        for scan_root in (self.config.resolved_staging_root, self.config.resolved_archive_root):
            if not scan_root.exists():
                continue
            for root, _dirs, files in os.walk(scan_root, followlinks=False):
                root_p = Path(root)
                for name in files:
                    fp = root_p / name
                    if (
                        _AGENT_PARTIAL_RE.match(name)
                        and not fp.is_symlink()
                        and AtomicFS.unlink_if_exists(fp)
                    ):
                        cleaned_partial += 1

        return cleaned_tmp, cleaned_partial


def ensure_cast_media_type(value: str) -> MediaType:
    return cast(MediaType, value)
