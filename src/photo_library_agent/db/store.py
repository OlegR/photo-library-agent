"""Unified SQLite WAL data store (SIMP-002 / ADR-001)."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

import numpy as np

from photo_library_agent.contracts import (
    ApproxBucket,
    ArchiveItemRecord,
    DatePrecision,
    DateSource,
    DryRunPlan,
    DryRunPlanRecord,
    ExecutionState,
    FolderCursorRecord,
    IndexMetadataRecord,
    ItemType,
    MediaType,
    PlanMode,
    PlannedActionType,
    PlanStatus,
    PreferenceKey,
    PreferenceRecord,
    PreferenceUpdatedBy,
    StagingJournalRecord,
)
from photo_library_agent.db.schema import ensure_schema

_DELETE_CHUNK_SIZE = 500
_VALID_CHECKPOINT_MODES = frozenset({"PASSIVE", "FULL", "TRUNCATE"})


def utc_now_iso() -> str:
    """Return current UTC ISO-8601 timestamp."""
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True, slots=True)
class ArchiveComparisonTable:
    """Compact typed NumPy projection of readable archive_items (ADR-004 100k RAM guard)."""

    paths: list[str]
    media_types: list[MediaType]
    format_exts: list[str]
    widths: list[int | None]
    heights: list[int | None]
    exif_makes: list[str | None]
    exif_models: list[str | None]
    date_precisions: list[DatePrecision]
    resolved_timestamps: list[str | None]
    phashes_u64: np.ndarray
    has_phash: np.ndarray


class LibraryDB:
    """Single compact SQLite WAL store for archive index, cursors, plans, and journal."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._tx_depth = 0

    def connect(self) -> sqlite3.Connection:
        """Open connection with ADR-001 PRAGMAs and ensure schema_version = 2."""
        if self._conn is not None:
            return self._conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with contextlib.suppress(OSError):
            os.chmod(self.db_path.parent, 0o700)
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute("PRAGMA cache_size = -32768;")
            ensure_schema(conn)
            with contextlib.suppress(OSError):
                os.chmod(self.db_path, 0o600)
        except Exception:
            conn.close()
            raise
        self._conn = conn
        return conn

    def close(self) -> None:
        """Close the database connection if open."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None
            self._tx_depth = 0

    def __enter__(self) -> LibraryDB:
        self.connect()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        return self.connect()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute block inside BEGIN IMMEDIATE (outer) or SAVEPOINT (nested)."""
        connection = self.connect()
        depth = self._tx_depth
        is_outer = depth == 0
        sp_name = f"sp_{depth}"
        if is_outer:
            connection.execute("BEGIN IMMEDIATE;")
        else:
            connection.execute(f"SAVEPOINT {sp_name};")
        self._tx_depth += 1
        try:
            yield connection
        except BaseException:
            self._tx_depth -= 1
            if is_outer:
                if connection.in_transaction:
                    connection.execute("ROLLBACK;")
            else:
                if connection.in_transaction:
                    connection.execute(f"ROLLBACK TO SAVEPOINT {sp_name};")
                    connection.execute(f"RELEASE SAVEPOINT {sp_name};")
            raise
        else:
            self._tx_depth -= 1
            if is_outer:
                if connection.in_transaction:
                    try:
                        connection.execute("COMMIT;")
                    except BaseException:
                        if connection.in_transaction:
                            with contextlib.suppress(sqlite3.Error):
                                connection.execute("ROLLBACK;")
                        raise
            else:
                if connection.in_transaction:
                    connection.execute(f"RELEASE SAVEPOINT {sp_name};")

    def checkpoint_wal(self, mode: Literal["PASSIVE", "FULL", "TRUNCATE"] = "FULL") -> None:
        """Flush WAL frames into the main database file."""
        if mode not in _VALID_CHECKPOINT_MODES:
            raise ValueError(f"Unsupported WAL checkpoint mode: {mode!r}")
        self.conn.execute(f"PRAGMA wal_checkpoint({mode});")

    def get_index_metadata(self) -> IndexMetadataRecord:
        row = self.conn.execute(
            "SELECT schema_version, index_version, perceptual_hash_algo_version, last_scan_at "
            "FROM index_metadata WHERE id = 1"
        ).fetchone()
        if row is None:
            raise RuntimeError("Missing index_metadata singleton row.")
        return IndexMetadataRecord(
            schema_version=int(row["schema_version"]),
            index_version=int(row["index_version"]),
            perceptual_hash_algo_version=str(row["perceptual_hash_algo_version"]),
            last_scan_at=cast(str | None, row["last_scan_at"]),
        )

    def update_last_scan_at(self, last_scan_at: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE index_metadata SET last_scan_at = ? WHERE id = 1",
                (last_scan_at,),
            )

    def increment_index_version(self, last_scan_at: str | None = None) -> int:
        """Increment index_version atomically and optionally update last_scan_at."""
        with self.transaction() as conn:
            if last_scan_at is not None:
                conn.execute(
                    "UPDATE index_metadata SET index_version = index_version + 1, "
                    "last_scan_at = ? WHERE id = 1",
                    (last_scan_at,),
                )
            else:
                conn.execute(
                    "UPDATE index_metadata SET index_version = index_version + 1 WHERE id = 1"
                )
            row = conn.execute("SELECT index_version FROM index_metadata WHERE id = 1").fetchone()
            assert row is not None
            return int(row[0])

    def upsert_archive_item(self, item: ArchiveItemRecord) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO archive_items (
                    path, media_type, format_ext, size, mtime, width, height,
                    original_sha256, post_edit_sha256, xmp_sha256, pixel_hash, perceptual_hash,
                    exif_make, exif_model, exif_completeness_score, content_identifier,
                    original_exif_date, date_precision, date_source, approx_bucket,
                    resolved_timestamp, counter_seq, is_unreadable, error_note, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?
                )
                ON CONFLICT(path) DO UPDATE SET
                    media_type = excluded.media_type,
                    format_ext = excluded.format_ext,
                    size = excluded.size,
                    mtime = excluded.mtime,
                    width = excluded.width,
                    height = excluded.height,
                    original_sha256 = excluded.original_sha256,
                    post_edit_sha256 = excluded.post_edit_sha256,
                    xmp_sha256 = excluded.xmp_sha256,
                    pixel_hash = excluded.pixel_hash,
                    perceptual_hash = excluded.perceptual_hash,
                    exif_make = excluded.exif_make,
                    exif_model = excluded.exif_model,
                    exif_completeness_score = excluded.exif_completeness_score,
                    content_identifier = excluded.content_identifier,
                    original_exif_date = excluded.original_exif_date,
                    date_precision = excluded.date_precision,
                    date_source = excluded.date_source,
                    approx_bucket = excluded.approx_bucket,
                    resolved_timestamp = excluded.resolved_timestamp,
                    counter_seq = excluded.counter_seq,
                    is_unreadable = excluded.is_unreadable,
                    error_note = excluded.error_note,
                    updated_at = excluded.updated_at
                """,
                (
                    item.path,
                    item.media_type,
                    item.format_ext,
                    item.size,
                    item.mtime,
                    item.width,
                    item.height,
                    item.original_sha256,
                    item.post_edit_sha256,
                    item.xmp_sha256,
                    item.pixel_hash,
                    item.perceptual_hash,
                    item.exif_make,
                    item.exif_model,
                    item.exif_completeness_score,
                    item.content_identifier,
                    item.original_exif_date,
                    item.date_precision,
                    item.date_source,
                    item.approx_bucket,
                    item.resolved_timestamp,
                    item.counter_seq,
                    1 if item.is_unreadable else 0,
                    item.error_note,
                    item.updated_at,
                ),
            )

    def get_archive_item_by_path(self, path: str) -> ArchiveItemRecord | None:
        row = self.conn.execute("SELECT * FROM archive_items WHERE path = ?", (path,)).fetchone()
        return _row_to_archive_item(row) if row is not None else None

    def list_archive_items(self) -> list[ArchiveItemRecord]:
        rows = self.conn.execute("SELECT * FROM archive_items ORDER BY path").fetchall()
        return [_row_to_archive_item(row) for row in rows]

    @staticmethod
    def build_archive_comparison_table(
        items: Sequence[ArchiveItemRecord],
    ) -> ArchiveComparisonTable:
        """Build compact typed NumPy projection from ArchiveItemRecord sequence (no extra SQL)."""
        readable = [item for item in items if not item.is_unreadable]
        n = len(readable)
        paths: list[str] = []
        media_types: list[MediaType] = []
        format_exts: list[str] = []
        widths: list[int | None] = []
        heights: list[int | None] = []
        exif_makes: list[str | None] = []
        exif_models: list[str | None] = []
        date_precisions: list[DatePrecision] = []
        resolved_timestamps: list[str | None] = []
        phashes_u64 = np.zeros(n, dtype=np.uint64)
        has_phash = np.zeros(n, dtype=np.bool_)

        for idx, item in enumerate(readable):
            paths.append(item.path)
            media_types.append(item.media_type)
            format_exts.append(item.format_ext)
            widths.append(item.width)
            heights.append(item.height)
            exif_makes.append(item.exif_make)
            exif_models.append(item.exif_model)
            date_precisions.append(item.date_precision)
            resolved_timestamps.append(item.resolved_timestamp)
            if item.perceptual_hash is not None:
                phashes_u64[idx] = int(item.perceptual_hash) & 0xFFFFFFFFFFFFFFFF
                has_phash[idx] = True

        return ArchiveComparisonTable(
            paths=paths,
            media_types=media_types,
            format_exts=format_exts,
            widths=widths,
            heights=heights,
            exif_makes=exif_makes,
            exif_models=exif_models,
            date_precisions=date_precisions,
            resolved_timestamps=resolved_timestamps,
            phashes_u64=phashes_u64,
            has_phash=has_phash,
        )

    def load_archive_comparison_table(self) -> ArchiveComparisonTable:
        """Load compact readable archive projection + NumPy uint64 pHashes (ADR-004)."""
        rows = self.conn.execute(
            "SELECT path, media_type, format_ext, width, height, perceptual_hash, "
            "exif_make, exif_model, date_precision, resolved_timestamp "
            "FROM archive_items WHERE is_unreadable = 0 ORDER BY path"
        ).fetchall()
        n = len(rows)
        paths: list[str] = []
        media_types: list[MediaType] = []
        format_exts: list[str] = []
        widths: list[int | None] = []
        heights: list[int | None] = []
        exif_makes: list[str | None] = []
        exif_models: list[str | None] = []
        date_precisions: list[DatePrecision] = []
        resolved_timestamps: list[str | None] = []
        phashes_u64 = np.zeros(n, dtype=np.uint64)
        has_phash = np.zeros(n, dtype=np.bool_)

        for idx, row in enumerate(rows):
            paths.append(str(row["path"]))
            media_types.append(cast(MediaType, row["media_type"]))
            format_exts.append(str(row["format_ext"]))
            widths.append(int(row["width"]) if row["width"] is not None else None)
            heights.append(int(row["height"]) if row["height"] is not None else None)
            exif_makes.append(str(row["exif_make"]) if row["exif_make"] is not None else None)
            exif_models.append(str(row["exif_model"]) if row["exif_model"] is not None else None)
            date_precisions.append(cast(DatePrecision, row["date_precision"]))
            resolved_timestamps.append(
                str(row["resolved_timestamp"]) if row["resolved_timestamp"] is not None else None
            )
            ph = row["perceptual_hash"]
            if ph is not None:
                phashes_u64[idx] = int(ph) & 0xFFFFFFFFFFFFFFFF
                has_phash[idx] = True

        return ArchiveComparisonTable(
            paths=paths,
            media_types=media_types,
            format_exts=format_exts,
            widths=widths,
            heights=heights,
            exif_makes=exif_makes,
            exif_models=exif_models,
            date_precisions=date_precisions,
            resolved_timestamps=resolved_timestamps,
            phashes_u64=phashes_u64,
            has_phash=has_phash,
        )

    def list_approx_archive_items(self) -> list[ArchiveItemRecord]:
        rows = self.conn.execute(
            "SELECT * FROM archive_items "
            "WHERE date_precision IN ('month_approx', 'year_approx') ORDER BY path"
        ).fetchall()
        return [_row_to_archive_item(row) for row in rows]

    def delete_archive_items_by_paths(self, paths: Sequence[str]) -> int:
        if not paths:
            return 0
        deleted = 0
        with self.transaction() as conn:
            for offset in range(0, len(paths), _DELETE_CHUNK_SIZE):
                chunk = paths[offset : offset + _DELETE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"DELETE FROM archive_items WHERE path IN ({placeholders})",
                    tuple(chunk),
                )
                deleted += cur.rowcount
        return deleted

    def reset_perceptual_hashes_for_algo(self, algo_version: str) -> tuple[int, int]:
        """Clear stale perceptual_hash values and record active algo version atomically."""
        with self.transaction() as conn:
            arch_cur = conn.execute(
                "UPDATE archive_items SET perceptual_hash = NULL WHERE perceptual_hash IS NOT NULL"
            )
            nd_cur = conn.execute(
                "UPDATE staging_journal SET perceptual_hash = NULL "
                "WHERE execution_state = 'NEEDS_DATE' AND perceptual_hash IS NOT NULL"
            )
            conn.execute(
                "UPDATE index_metadata SET perceptual_hash_algo_version = ? WHERE id = 1",
                (algo_version,),
            )
            return arch_cur.rowcount, nd_cur.rowcount

    def list_archive_photo_paths_missing_phash(self) -> list[tuple[str, str]]:
        """Return (rel_path, format_ext) for readable archive photos lacking perceptual_hash."""
        rows = self.conn.execute(
            "SELECT path, format_ext FROM archive_items "
            "WHERE media_type = 'photo' AND is_unreadable = 0 AND perceptual_hash IS NULL "
            "ORDER BY path"
        ).fetchall()
        return [(str(row["path"]), str(row["format_ext"])) for row in rows]

    def update_archive_perceptual_hashes_batch(
        self, updates: Sequence[tuple[int | None, str]]
    ) -> int:
        """Persist (perceptual_hash, path) pairs in a single transaction."""
        if not updates:
            return 0
        with self.transaction() as conn:
            cur = conn.executemany(
                "UPDATE archive_items SET perceptual_hash = ? WHERE path = ?",
                updates,
            )
            return cur.rowcount

    def mark_archive_item_unreadable(
        self, path: str, error_note: str, updated_at: str | None = None
    ) -> None:
        """Flag archive_items row unreadable without modifying <ARCHIVE_ROOT>."""
        ts = updated_at or utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                "UPDATE archive_items SET is_unreadable = 1, error_note = ?, "
                "perceptual_hash = NULL, updated_at = ? WHERE path = ?",
                (error_note, ts, path),
            )

    def get_folder_cursor(self, folder_key: str) -> FolderCursorRecord | None:
        row = self.conn.execute(
            "SELECT folder_key, anchor_date, anchor_time, max_counter_seq "
            "FROM folder_cursors WHERE folder_key = ?",
            (folder_key,),
        ).fetchone()
        if row is None:
            return None
        return FolderCursorRecord(
            folder_key=str(row["folder_key"]),
            anchor_date=str(row["anchor_date"]),
            anchor_time=str(row["anchor_time"]),
            max_counter_seq=int(row["max_counter_seq"]),
        )

    def upsert_folder_cursor_monotonic(
        self,
        folder_key: str,
        anchor_date: str,
        anchor_time: str,
        max_counter_seq: int,
    ) -> FolderCursorRecord:
        """Insert or advance folder_cursors strictly monotonically (never rolls backward)."""
        with self.transaction() as conn:
            existing = self.get_folder_cursor(folder_key)
            if existing is None:
                conn.execute(
                    "INSERT INTO folder_cursors (folder_key, anchor_date, anchor_time, "
                    "max_counter_seq) VALUES (?, ?, ?, ?)",
                    (folder_key, anchor_date, anchor_time, max_counter_seq),
                )
                return FolderCursorRecord(
                    folder_key=folder_key,
                    anchor_date=anchor_date,
                    anchor_time=anchor_time,
                    max_counter_seq=max_counter_seq,
                )

            new_seq = max(existing.max_counter_seq, max_counter_seq)
            if (anchor_date, anchor_time) >= (existing.anchor_date, existing.anchor_time):
                new_date, new_time = anchor_date, anchor_time
            else:
                new_date, new_time = existing.anchor_date, existing.anchor_time

            conn.execute(
                "UPDATE folder_cursors SET anchor_date = ?, anchor_time = ?, "
                "max_counter_seq = ? WHERE folder_key = ?",
                (new_date, new_time, new_seq, folder_key),
            )
            return FolderCursorRecord(
                folder_key=folder_key,
                anchor_date=new_date,
                anchor_time=new_time,
                max_counter_seq=new_seq,
            )

    def save_dry_run_plan(self, plan: DryRunPlan) -> None:
        source_scope_json = json.dumps(
            [item.model_dump(mode="json") for item in plan.source_scope],
            ensure_ascii=False,
        )
        plan_payload_json = plan.model_dump_json()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO dry_run_plans (
                    plan_token, created_at, expires_at, mode, index_version,
                    source_scope_json, plan_payload_json, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING')
                """,
                (
                    plan.plan_token,
                    plan.created_at.isoformat(),
                    plan.expires_at.isoformat(),
                    plan.mode,
                    plan.index_version,
                    source_scope_json,
                    plan_payload_json,
                ),
            )

    def get_dry_run_plan(self, plan_token: str) -> DryRunPlanRecord | None:
        row = self.conn.execute(
            "SELECT * FROM dry_run_plans WHERE plan_token = ?", (plan_token,)
        ).fetchone()
        if row is None:
            return None
        return _row_to_plan_record(row)

    def list_plans_by_status(self, status: PlanStatus) -> list[DryRunPlanRecord]:
        rows = self.conn.execute(
            "SELECT * FROM dry_run_plans WHERE status = ? ORDER BY created_at", (status,)
        ).fetchall()
        return [_row_to_plan_record(row) for row in rows]

    def transition_plan_status(
        self,
        plan_token: str,
        expected_status: PlanStatus,
        new_status: PlanStatus,
    ) -> bool:
        """Atomically transition dry_run_plans.status only if current status matches."""
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE dry_run_plans SET status = ? WHERE plan_token = ? AND status = ?",
                (new_status, plan_token, expected_status),
            )
            return cur.rowcount == 1

    def upsert_staging_journal(self, row: StagingJournalRecord) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO staging_journal (
                    item_id, item_type, needs_date_batch_id, source_path, current_path,
                    file_size, staged_tmp_path, staged_xmp_tmp_path, target_path,
                    xmp_source_path, xmp_target_path, media_target_placed,
                    original_inbox_folder, anomaly_reasons_json, pre_1995_confirmed,
                    richer_exif_for_phase2, original_sha256, post_edit_sha256,
                    original_xmp_sha256, post_edit_xmp_sha256, pixel_hash,
                    perceptual_hash, width, height, exif_make, exif_model,
                    exif_completeness_score, content_identifier, original_exif_date,
                    date_precision, date_source, approx_bucket, resolved_timestamp,
                    counter_seq, prior_execution_state, rollback_snapshot,
                    execution_state, planned_action, plan_token, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?
                )
                ON CONFLICT(item_id) DO UPDATE SET
                    item_type = excluded.item_type,
                    needs_date_batch_id = excluded.needs_date_batch_id,
                    source_path = excluded.source_path,
                    current_path = excluded.current_path,
                    file_size = excluded.file_size,
                    staged_tmp_path = excluded.staged_tmp_path,
                    staged_xmp_tmp_path = excluded.staged_xmp_tmp_path,
                    target_path = excluded.target_path,
                    xmp_source_path = excluded.xmp_source_path,
                    xmp_target_path = excluded.xmp_target_path,
                    media_target_placed = excluded.media_target_placed,
                    original_inbox_folder = excluded.original_inbox_folder,
                    anomaly_reasons_json = excluded.anomaly_reasons_json,
                    pre_1995_confirmed = excluded.pre_1995_confirmed,
                    richer_exif_for_phase2 = excluded.richer_exif_for_phase2,
                    original_sha256 = excluded.original_sha256,
                    post_edit_sha256 = excluded.post_edit_sha256,
                    original_xmp_sha256 = excluded.original_xmp_sha256,
                    post_edit_xmp_sha256 = excluded.post_edit_xmp_sha256,
                    pixel_hash = excluded.pixel_hash,
                    perceptual_hash = excluded.perceptual_hash,
                    width = excluded.width,
                    height = excluded.height,
                    exif_make = excluded.exif_make,
                    exif_model = excluded.exif_model,
                    exif_completeness_score = excluded.exif_completeness_score,
                    content_identifier = excluded.content_identifier,
                    original_exif_date = excluded.original_exif_date,
                    date_precision = excluded.date_precision,
                    date_source = excluded.date_source,
                    approx_bucket = excluded.approx_bucket,
                    resolved_timestamp = excluded.resolved_timestamp,
                    counter_seq = excluded.counter_seq,
                    prior_execution_state = excluded.prior_execution_state,
                    rollback_snapshot = excluded.rollback_snapshot,
                    execution_state = excluded.execution_state,
                    planned_action = excluded.planned_action,
                    plan_token = excluded.plan_token,
                    updated_at = excluded.updated_at
                """,
                (
                    row.item_id,
                    row.item_type,
                    row.needs_date_batch_id,
                    row.source_path,
                    row.current_path,
                    row.file_size,
                    row.staged_tmp_path,
                    row.staged_xmp_tmp_path,
                    row.target_path,
                    row.xmp_source_path,
                    row.xmp_target_path,
                    1 if row.media_target_placed else 0,
                    row.original_inbox_folder,
                    row.anomaly_reasons_json,
                    1 if row.pre_1995_confirmed else 0,
                    1 if row.richer_exif_for_phase2 else 0,
                    row.original_sha256,
                    row.post_edit_sha256,
                    row.original_xmp_sha256,
                    row.post_edit_xmp_sha256,
                    row.pixel_hash,
                    row.perceptual_hash,
                    row.width,
                    row.height,
                    row.exif_make,
                    row.exif_model,
                    row.exif_completeness_score,
                    row.content_identifier,
                    row.original_exif_date,
                    row.date_precision,
                    row.date_source,
                    row.approx_bucket,
                    row.resolved_timestamp,
                    row.counter_seq,
                    row.prior_execution_state,
                    row.rollback_snapshot,
                    row.execution_state,
                    row.planned_action,
                    row.plan_token,
                    row.created_at,
                    row.updated_at,
                ),
            )

    def get_staging_journal(self, item_id: str) -> StagingJournalRecord | None:
        row = self.conn.execute(
            "SELECT * FROM staging_journal WHERE item_id = ?", (item_id,)
        ).fetchone()
        return _row_to_journal(row) if row is not None else None

    def list_staging_journal_by_states(
        self, states: Sequence[ExecutionState]
    ) -> list[StagingJournalRecord]:
        if not states:
            return []
        placeholders = ",".join("?" for _ in states)
        rows = self.conn.execute(
            f"SELECT * FROM staging_journal WHERE execution_state IN ({placeholders}) "
            "ORDER BY created_at, item_id",
            tuple(states),
        ).fetchall()
        return [_row_to_journal(row) for row in rows]

    def list_all_referenced_staged_paths(self) -> set[str]:
        """Return staged_tmp_path and staged_xmp_tmp_path still referenced by journal rows."""
        rows = self.conn.execute(
            "SELECT staged_tmp_path, staged_xmp_tmp_path FROM staging_journal "
            "WHERE staged_tmp_path IS NOT NULL OR staged_xmp_tmp_path IS NOT NULL"
        ).fetchall()
        refs: set[str] = set()
        for row in rows:
            if row["staged_tmp_path"] is not None:
                refs.add(str(row["staged_tmp_path"]))
            if row["staged_xmp_tmp_path"] is not None:
                refs.add(str(row["staged_xmp_tmp_path"]))
        return refs

    def list_active_planned_targets(self, exclude_plan_token: str | None = None) -> set[str]:
        """Collect target paths from active PENDING/EXECUTING plans (AUD-003 collision guard)."""
        rows = self.conn.execute(
            "SELECT plan_token, plan_payload_json FROM dry_run_plans "
            "WHERE status IN ('PENDING', 'EXECUTING')"
        ).fetchall()
        targets: set[str] = set()
        for row in rows:
            if exclude_plan_token is not None and str(row["plan_token"]) == exclude_plan_token:
                continue
            plan = DryRunPlan.model_validate_json(str(row["plan_payload_json"]))
            for action in plan.all_actions:
                targets.add(action.target_path)
                if action.xmp_target_path is not None:
                    targets.add(action.xmp_target_path)
        return targets

    def delete_staging_journal_by_states(self, states: Sequence[ExecutionState]) -> int:
        if not states:
            return 0
        with self.transaction() as conn:
            placeholders = ",".join("?" for _ in states)
            cur = conn.execute(
                f"DELETE FROM staging_journal WHERE execution_state IN ({placeholders})",
                tuple(states),
            )
            return cur.rowcount

    def list_needs_date_missing_phash(self) -> list[StagingJournalRecord]:
        """Return active NEEDS_DATE media rows needing perceptual_hash backfill."""
        rows = self.conn.execute(
            "SELECT * FROM staging_journal "
            "WHERE execution_state = 'NEEDS_DATE' AND item_type = 'MEDIA' "
            "AND perceptual_hash IS NULL ORDER BY created_at, item_id"
        ).fetchall()
        return [_row_to_journal(row) for row in rows]

    def update_staging_journal_perceptual_hashes_batch(
        self, updates: Sequence[tuple[int | None, str, str]]
    ) -> int:
        """Persist (perceptual_hash, updated_at, item_id) pairs on staging_journal."""
        if not updates:
            return 0
        with self.transaction() as conn:
            cur = conn.executemany(
                "UPDATE staging_journal SET perceptual_hash = ?, updated_at = ? WHERE item_id = ?",
                updates,
            )
            return cur.rowcount

    def list_preference_rows(self) -> list[PreferenceRecord]:
        """Return persisted preference_memory overrides ordered by key (corrupt-row resilient)."""
        valid_keys = frozenset(
            {
                "blur_laplacian_threshold",
                "exposure_clip_ratio",
                "variant_similarity_threshold",
                "burst_similarity_threshold",
            }
        )
        valid_updaters = frozenset({"default", "cli", "agent_confirmed"})
        rows = self.conn.execute(
            "SELECT key, value, updated_at, updated_by FROM preference_memory ORDER BY key"
        ).fetchall()
        out: list[PreferenceRecord] = []
        for row in rows:
            raw_key = str(row["key"])
            if raw_key not in valid_keys:
                continue
            raw_val = row["value"]
            if isinstance(raw_val, bool):
                continue
            try:
                fval = float(raw_val)
            except (TypeError, ValueError):
                continue
            raw_by = str(row["updated_by"])
            updated_by: PreferenceUpdatedBy = (
                cast(PreferenceUpdatedBy, raw_by) if raw_by in valid_updaters else "default"
            )
            out.append(
                PreferenceRecord(
                    key=cast(PreferenceKey, raw_key),
                    value=fval,
                    updated_at=(str(row["updated_at"]) if row["updated_at"] is not None else None),
                    updated_by=updated_by,
                )
            )
        return out

    def upsert_preference_row(
        self,
        key: PreferenceKey,
        value: float,
        updated_by: PreferenceUpdatedBy,
        updated_at: str | None = None,
    ) -> PreferenceRecord:
        """Insert or update a persisted preference_memory row."""
        ts = updated_at or utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO preference_memory (key, value, updated_at, updated_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                (key, float(value), ts, updated_by),
            )
        return PreferenceRecord(key=key, value=float(value), updated_at=ts, updated_by=updated_by)

    def delete_preference_row(self, key: PreferenceKey) -> bool:
        """Delete a single persisted preference override; return True if a row existed."""
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM preference_memory WHERE key = ?", (key,))
            return cur.rowcount > 0

    def clear_preference_rows(self) -> int:
        """Delete all persisted preference overrides."""
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM preference_memory")
            return cur.rowcount

    def delete_staging_journal_row(self, item_id: str) -> None:
        with self.transaction() as conn:
            conn.execute("DELETE FROM staging_journal WHERE item_id = ?", (item_id,))


def _row_to_archive_item(row: sqlite3.Row) -> ArchiveItemRecord:
    return ArchiveItemRecord(
        path=str(row["path"]),
        media_type=cast(MediaType, row["media_type"]),
        format_ext=str(row["format_ext"]),
        size=int(row["size"]),
        mtime=int(row["mtime"]),
        width=cast(int | None, row["width"]),
        height=cast(int | None, row["height"]),
        original_sha256=str(row["original_sha256"]),
        post_edit_sha256=cast(str | None, row["post_edit_sha256"]),
        xmp_sha256=cast(str | None, row["xmp_sha256"]),
        pixel_hash=cast(str | None, row["pixel_hash"]),
        perceptual_hash=cast(int | None, row["perceptual_hash"]),
        exif_make=cast(str | None, row["exif_make"]),
        exif_model=cast(str | None, row["exif_model"]),
        exif_completeness_score=int(row["exif_completeness_score"]),
        content_identifier=cast(str | None, row["content_identifier"]),
        original_exif_date=cast(str | None, row["original_exif_date"]),
        date_precision=cast(DatePrecision, row["date_precision"]),
        date_source=cast(DateSource | None, row["date_source"]),
        approx_bucket=cast(ApproxBucket | None, row["approx_bucket"]),
        resolved_timestamp=cast(str | None, row["resolved_timestamp"]),
        counter_seq=cast(int | None, row["counter_seq"]),
        is_unreadable=bool(row["is_unreadable"]),
        error_note=cast(str | None, row["error_note"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_plan_record(row: sqlite3.Row) -> DryRunPlanRecord:
    return DryRunPlanRecord(
        plan_token=str(row["plan_token"]),
        created_at=str(row["created_at"]),
        expires_at=str(row["expires_at"]),
        mode=cast(PlanMode, row["mode"]),
        index_version=int(row["index_version"]),
        source_scope_json=str(row["source_scope_json"]),
        plan_payload_json=str(row["plan_payload_json"]),
        status=cast(PlanStatus, row["status"]),
    )


def _row_to_journal(row: sqlite3.Row) -> StagingJournalRecord:
    return StagingJournalRecord(
        item_id=str(row["item_id"]),
        item_type=cast(ItemType, row["item_type"]),
        needs_date_batch_id=cast(str | None, row["needs_date_batch_id"]),
        source_path=str(row["source_path"]),
        current_path=str(row["current_path"]),
        file_size=int(row["file_size"]),
        staged_tmp_path=cast(str | None, row["staged_tmp_path"]),
        staged_xmp_tmp_path=cast(str | None, row["staged_xmp_tmp_path"]),
        target_path=cast(str | None, row["target_path"]),
        xmp_source_path=cast(str | None, row["xmp_source_path"]),
        xmp_target_path=cast(str | None, row["xmp_target_path"]),
        media_target_placed=bool(row["media_target_placed"]),
        original_inbox_folder=cast(str | None, row["original_inbox_folder"]),
        anomaly_reasons_json=str(row["anomaly_reasons_json"]),
        pre_1995_confirmed=bool(row["pre_1995_confirmed"]),
        richer_exif_for_phase2=bool(row["richer_exif_for_phase2"]),
        original_sha256=str(row["original_sha256"]),
        post_edit_sha256=cast(str | None, row["post_edit_sha256"]),
        original_xmp_sha256=cast(str | None, row["original_xmp_sha256"]),
        post_edit_xmp_sha256=cast(str | None, row["post_edit_xmp_sha256"]),
        pixel_hash=cast(str | None, row["pixel_hash"]),
        perceptual_hash=cast(int | None, row["perceptual_hash"]),
        width=cast(int | None, row["width"]),
        height=cast(int | None, row["height"]),
        exif_make=cast(str | None, row["exif_make"]),
        exif_model=cast(str | None, row["exif_model"]),
        exif_completeness_score=int(row["exif_completeness_score"]),
        content_identifier=cast(str | None, row["content_identifier"]),
        original_exif_date=cast(str | None, row["original_exif_date"]),
        date_precision=cast(DatePrecision | None, row["date_precision"]),
        date_source=cast(DateSource | None, row["date_source"]),
        approx_bucket=cast(ApproxBucket | None, row["approx_bucket"]),
        resolved_timestamp=cast(str | None, row["resolved_timestamp"]),
        counter_seq=cast(int | None, row["counter_seq"]),
        prior_execution_state=cast(Literal["NEEDS_DATE"] | None, row["prior_execution_state"]),
        rollback_snapshot=cast(str | None, row["rollback_snapshot"]),
        execution_state=cast(ExecutionState, row["execution_state"]),
        planned_action=cast(PlannedActionType | None, row["planned_action"]),
        plan_token=cast(str | None, row["plan_token"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )
