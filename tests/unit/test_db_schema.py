"""Unit tests for LibraryDB schema_version = 2, v1->v2 migrations, WAL PRAGMAs, and stores."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from photo_library_agent.contracts import ArchiveItemRecord, StagingJournalRecord
from photo_library_agent.db import SCHEMA_VERSION, LibraryDB

_V1_MIGRATION_TEST_SQL = """
CREATE TABLE index_metadata (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    schema_version INTEGER NOT NULL,
    index_version INTEGER NOT NULL DEFAULT 0,
    perceptual_hash_algo_version TEXT NOT NULL DEFAULT 'phash_dct64_v1',
    last_scan_at TEXT
);
INSERT INTO index_metadata (id, schema_version, index_version, perceptual_hash_algo_version)
VALUES (1, 1, 7, 'phash_dct64_v1');

CREATE TABLE archive_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL CHECK (media_type IN ('photo', 'video')),
    format_ext TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime INTEGER NOT NULL,
    width INTEGER,
    height INTEGER,
    original_sha256 TEXT NOT NULL,
    post_edit_sha256 TEXT,
    xmp_sha256 TEXT,
    pixel_hash TEXT,
    perceptual_hash INTEGER,
    exif_make TEXT,
    exif_model TEXT,
    exif_completeness_score INTEGER NOT NULL DEFAULT 0,
    content_identifier TEXT,
    original_exif_date TEXT,
    date_precision TEXT NOT NULL CHECK (date_precision IN (
        'exact', 'filename_parsed', 'shifted_clock', 'day_approx',
        'month_approx', 'year_approx', 'legacy_unparsed'
    )),
    date_source TEXT CHECK (date_source IN (
        'internal_exif', 'container_tag', 'internal_xmp', 'sidecar_xmp',
        'filename_parsed', 'inherited_raw', 'manual_exact', 'manual_shift',
        'manual_tz', 'manual_approx', 'archive_path'
    )),
    approx_bucket TEXT CHECK (approx_bucket IN (
        'm1_default', 'morning', 'midday', 'sunset', 'evening', 'night'
    )),
    resolved_timestamp TEXT,
    counter_seq INTEGER,
    is_unreadable INTEGER NOT NULL DEFAULT 0,
    error_note TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_archive_orig_sha ON archive_items(original_sha256);
CREATE INDEX idx_archive_post_sha
    ON archive_items(post_edit_sha256) WHERE post_edit_sha256 IS NOT NULL;
CREATE INDEX idx_archive_pixel
    ON archive_items(pixel_hash) WHERE pixel_hash IS NOT NULL;
CREATE INDEX idx_archive_cid
    ON archive_items(content_identifier) WHERE content_identifier IS NOT NULL;
CREATE INDEX idx_archive_precision_ts
    ON archive_items(date_precision, resolved_timestamp);

CREATE TABLE folder_cursors (
    folder_key TEXT PRIMARY KEY,
    anchor_date TEXT NOT NULL,
    anchor_time TEXT NOT NULL,
    max_counter_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE dry_run_plans (
    plan_token TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('INBOX', 'NEEDS_DATE_REENTRY')),
    index_version INTEGER NOT NULL,
    source_scope_json TEXT NOT NULL,
    plan_payload_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'PENDING', 'EXECUTING', 'CONSUMED', 'EXPIRED', 'ABORTED'
    ))
);

CREATE TABLE staging_journal (
    item_id TEXT PRIMARY KEY,
    item_type TEXT NOT NULL CHECK (item_type IN ('MEDIA', 'STANDALONE_XMP')),
    needs_date_batch_id TEXT,
    source_path TEXT NOT NULL,
    current_path TEXT NOT NULL,
    file_size INTEGER NOT NULL DEFAULT 0,
    staged_tmp_path TEXT,
    staged_xmp_tmp_path TEXT,
    target_path TEXT,
    xmp_source_path TEXT,
    xmp_target_path TEXT,
    media_target_placed INTEGER NOT NULL DEFAULT 0,
    original_inbox_folder TEXT,
    anomaly_reasons_json TEXT NOT NULL DEFAULT '[]',
    pre_1995_confirmed INTEGER NOT NULL DEFAULT 0,
    richer_exif_for_phase2 INTEGER NOT NULL DEFAULT 0,
    original_sha256 TEXT NOT NULL,
    post_edit_sha256 TEXT,
    original_xmp_sha256 TEXT,
    post_edit_xmp_sha256 TEXT,
    pixel_hash TEXT,
    perceptual_hash INTEGER,
    width INTEGER,
    height INTEGER,
    exif_make TEXT,
    exif_model TEXT,
    exif_completeness_score INTEGER NOT NULL DEFAULT 0,
    content_identifier TEXT,
    original_exif_date TEXT,
    date_precision TEXT CHECK (date_precision IN (
        'exact', 'filename_parsed', 'shifted_clock', 'day_approx',
        'month_approx', 'year_approx', 'legacy_unparsed'
    )),
    date_source TEXT CHECK (date_source IN (
        'internal_exif', 'container_tag', 'internal_xmp', 'sidecar_xmp',
        'filename_parsed', 'inherited_raw', 'manual_exact', 'manual_shift',
        'manual_tz', 'manual_approx', 'archive_path'
    )),
    approx_bucket TEXT CHECK (approx_bucket IN (
        'm1_default', 'morning', 'midday', 'sunset', 'evening', 'night'
    )),
    resolved_timestamp TEXT,
    counter_seq INTEGER,
    prior_execution_state TEXT CHECK (prior_execution_state IN ('NEEDS_DATE')),
    rollback_snapshot TEXT,
    execution_state TEXT NOT NULL CHECK (execution_state IN (
        'PLANNED', 'PRE_HASH_SAVED', 'STAGED_METADATA_WRITTEN',
        'ARCHIVED', 'QUARANTINED', 'NEEDS_DATE'
    )),
    planned_action TEXT CHECK (planned_action IN ('ARCHIVE', 'QUARANTINE', 'NEEDS_DATE')),
    plan_token TEXT REFERENCES dry_run_plans(plan_token),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_journal_state ON staging_journal(execution_state);
CREATE INDEX idx_journal_batch
    ON staging_journal(needs_date_batch_id) WHERE needs_date_batch_id IS NOT NULL;
CREATE INDEX idx_journal_plan ON staging_journal(plan_token) WHERE plan_token IS NOT NULL;
CREATE INDEX idx_journal_orig_sha ON staging_journal(original_sha256);
CREATE INDEX idx_journal_pixel ON staging_journal(pixel_hash) WHERE pixel_hash IS NOT NULL;
"""


def _sample_item(rel_path: str) -> ArchiveItemRecord:
    return ArchiveItemRecord(
        path=rel_path,
        media_type="photo",
        format_ext=".jpg",
        size=123,
        mtime=456,
        original_sha256="a" * 64,
        date_precision="exact",
        date_source="internal_exif",
        updated_at="2026-12-01T19:02:11+02:00",
    )


def test_schema_v2_creates_six_tables_and_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "library.db"
    with LibraryDB(db_path) as db:
        meta = db.get_index_metadata()
        assert meta.schema_version == SCHEMA_VERSION == 2
        assert meta.index_version == 0
        assert meta.perceptual_hash_algo_version == "phash_dct64_v1"

        tables = {
            str(r[0])
            for r in db.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert tables == {
            "index_metadata",
            "archive_items",
            "folder_cursors",
            "dry_run_plans",
            "staging_journal",
            "preference_memory",
        }

        indexes = {
            str(r[0])
            for r in db.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert len(indexes) == 10

        journal_mode = str(db.conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        fk = int(db.conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        busy = int(db.conn.execute("PRAGMA busy_timeout;").fetchone()[0])
        cache_size = int(db.conn.execute("PRAGMA cache_size;").fetchone()[0])

        assert journal_mode == "wal"
        assert fk == 1
        assert busy == 5000
        assert cache_size == -32768


def test_transaction_rolls_back_on_exception_and_cursor_is_monotonic(tmp_path: Path) -> None:
    db_path = tmp_path / "library.db"
    with LibraryDB(db_path) as db:
        with pytest.raises(RuntimeError, match="boom"), db.transaction():
            db.upsert_archive_item(
                _sample_item("2026/12 Грудень/2026-12-01/2026-12-01 (19-02-11).jpg")
            )
            raise RuntimeError("boom")

        assert db.list_archive_items() == []

        c1 = db.upsert_folder_cursor_monotonic("2009-07", "2009-07-02", "10:00:00", 20)
        c2 = db.upsert_folder_cursor_monotonic("2009-07", "2009-07-01", "09:00:00", 12)
        assert c1.max_counter_seq == 20
        assert c2.max_counter_seq == 20
        assert c2.anchor_date == "2009-07-02"
        assert c2.anchor_time == "10:00:00"


def test_nested_savepoint_and_base_exception_rollback(tmp_path: Path) -> None:
    db_path = tmp_path / "nested.db"
    with LibraryDB(db_path) as db:
        with db.transaction():
            db.upsert_archive_item(_sample_item("keep.jpg"))
            with pytest.raises(RuntimeError, match="inner"), db.transaction():
                db.upsert_archive_item(_sample_item("discard.jpg"))
                raise RuntimeError("inner")

        paths = [item.path for item in db.list_archive_items()]
        assert paths == ["keep.jpg"]

        # BaseException (KeyboardInterrupt) must cleanly roll back and reset _tx_depth
        with pytest.raises(KeyboardInterrupt), db.transaction():
            db.upsert_archive_item(_sample_item("interrupted.jpg"))
            raise KeyboardInterrupt()

        assert db._tx_depth == 0
        assert not db.conn.in_transaction
        assert [item.path for item in db.list_archive_items()] == ["keep.jpg"]


def test_chunked_delete_archive_items_handles_over_1000_paths(tmp_path: Path) -> None:
    db_path = tmp_path / "bulk.db"
    with LibraryDB(db_path) as db:
        all_paths = [f"2026/01 Січень/item_{i:04d}.jpg" for i in range(1200)]
        with db.transaction():
            for p in all_paths:
                db.upsert_archive_item(_sample_item(p))
        deleted = db.delete_archive_items_by_paths(all_paths)
        assert deleted == 1200
        assert db.list_archive_items() == []


def test_schema_rejects_future_schema_version(tmp_path: Path) -> None:
    db_path = tmp_path / "future.db"
    with LibraryDB(db_path) as db:
        db.conn.execute("UPDATE index_metadata SET schema_version = 99 WHERE id = 1")

    with pytest.raises(RuntimeError, match="Unsupported database schema_version=99"):
        LibraryDB(db_path).connect()


def test_check_constraints_enforced(tmp_path: Path) -> None:
    db_path = tmp_path / "checks.db"
    with LibraryDB(db_path) as db, pytest.raises(sqlite3.IntegrityError):
        db.conn.execute(
            "INSERT INTO archive_items (path, media_type, format_ext, size, mtime, "
            "original_sha256, date_precision, updated_at) "
            "VALUES ('bad.jpg', 'audio', '.jpg', 1, 1, 'abc', 'exact', '2026-01-01')"
        )


def test_v1_to_v2_migration_preserves_ids_rows_fks_indexes_and_manual_mtime(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v1.db"
    raw = sqlite3.connect(db_path)
    raw.executescript(_V1_MIGRATION_TEST_SQL)
    raw.execute(
        """
        INSERT INTO dry_run_plans (
            plan_token, created_at, expires_at, mode, index_version,
            source_scope_json, plan_payload_json, status
        ) VALUES ('plan-1', '2026-12-01T00:00:00+00:00', '2026-12-02T00:00:00+00:00',
                  'INBOX', 7, '[]', '{}', 'CONSUMED')
        """
    )
    raw.execute(
        """
        INSERT INTO archive_items (
            id, path, media_type, format_ext, size, mtime,
            original_sha256, date_precision, date_source, updated_at
        ) VALUES (
            42, '2026/12 Грудень/2026-12-01/2026-12-01 (10-00-00).jpg',
            'photo', '.jpg', 500, 123456, 'a' || '0',
            'exact', 'internal_exif', '2026-12-01T10:00:00Z'
        )
        """
    )
    raw.execute(
        """
        INSERT INTO staging_journal (
            item_id, item_type, needs_date_batch_id, source_path, current_path,
            file_size, original_sha256, date_precision, date_source, execution_state,
            planned_action, plan_token, created_at, updated_at
        ) VALUES (
            'item-nd-1', 'MEDIA', 'nd-batch-1', '/inbox/img.jpg', '/needs_date/img.jpg',
            100, 'b' || '0', NULL, NULL, 'NEEDS_DATE', 'NEEDS_DATE', 'plan-1',
            '2026-12-01T10:00:00Z', '2026-12-01T10:00:00Z'
        )
        """
    )
    raw.commit()
    raw.close()

    with LibraryDB(db_path) as db:
        meta = db.get_index_metadata()
        assert meta.schema_version == 2
        assert meta.index_version == 7

        row = db.conn.execute("SELECT id, path, date_source FROM archive_items").fetchone()
        assert row is not None
        assert int(row["id"]) == 42
        assert str(row["path"]) == "2026/12 Грудень/2026-12-01/2026-12-01 (10-00-00).jpg"

        indexes = {
            str(r[0])
            for r in db.conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert indexes == {
            "idx_archive_orig_sha",
            "idx_archive_post_sha",
            "idx_archive_pixel",
            "idx_archive_cid",
            "idx_archive_precision_ts",
            "idx_journal_state",
            "idx_journal_batch",
            "idx_journal_plan",
            "idx_journal_orig_sha",
            "idx_journal_pixel",
        }

        # Verify AUTOINCREMENT continues strictly above preserved id=42 and 'manual_mtime' works.
        db.upsert_archive_item(
            ArchiveItemRecord(
                path="2026/12 Грудень/2026-12-02/2026-12-02 (11-00-00).jpg",
                media_type="photo",
                format_ext=".jpg",
                size=600,
                mtime=789,
                original_sha256="c" * 64,
                date_precision="exact",
                date_source="manual_mtime",
                updated_at="2026-12-02T11:00:00+02:00",
            )
        )
        new_id_row = db.conn.execute(
            "SELECT id FROM archive_items WHERE path = ?",
            ("2026/12 Грудень/2026-12-02/2026-12-02 (11-00-00).jpg",),
        ).fetchone()
        assert new_id_row is not None and int(new_id_row["id"]) > 42

        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="item-nd-2",
                item_type="MEDIA",
                source_path="/inbox/mtime.jpg",
                current_path="/needs_date/mtime.jpg",
                original_sha256="d" * 64,
                date_precision="exact",
                date_source="manual_mtime",
                execution_state="NEEDS_DATE",
                created_at="2026-12-02T11:00:00Z",
                updated_at="2026-12-02T11:00:00Z",
            )
        )
        assert db.conn.execute("PRAGMA foreign_key_check;").fetchall() == []

        # Preference CRUD + CHECK enforcement
        pref = db.upsert_preference_row("blur_laplacian_threshold", 85.0, "cli")
        assert pref.value == 85.0
        assert [r.key for r in db.list_preference_rows()] == ["blur_laplacian_threshold"]
        with pytest.raises(sqlite3.IntegrityError):
            db.conn.execute(
                "INSERT INTO preference_memory (key, value, updated_at, updated_by) "
                "VALUES ('bad', 1.0, '2026-12-01', 'unknown_actor')"
            )
        assert db.delete_preference_row("blur_laplacian_threshold") is True
        assert db.delete_preference_row("blur_laplacian_threshold") is False


def test_v1_to_v2_migration_preserves_high_sqlite_sequence_and_rolls_back_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Deleted rows above max(id) keep sqlite_sequence above previous high-water mark.
    seq_db_path = tmp_path / "seq_v1.db"
    raw_seq = sqlite3.connect(seq_db_path)
    raw_seq.executescript(_V1_MIGRATION_TEST_SQL)
    raw_seq.execute(
        """
        INSERT INTO archive_items (
            id, path, media_type, format_ext, size, mtime,
            original_sha256, date_precision, date_source, updated_at
        ) VALUES (
            100, 'temp.jpg', 'photo', '.jpg', 10, 10,
            'a' || '0', 'exact', 'internal_exif', '2026-12-01T00:00:00Z'
        )
        """
    )
    raw_seq.execute("DELETE FROM archive_items WHERE id = 100")
    raw_seq.execute(
        """
        INSERT INTO archive_items (
            id, path, media_type, format_ext, size, mtime,
            original_sha256, date_precision, date_source, updated_at
        ) VALUES (
            5, 'keep.jpg', 'photo', '.jpg', 10, 10,
            'b' || '0', 'exact', 'internal_exif', '2026-12-01T00:00:00Z'
        )
        """
    )
    raw_seq.commit()
    raw_seq.close()

    with LibraryDB(seq_db_path) as db:
        db.upsert_archive_item(_sample_item("next.jpg"))
        next_row = db.conn.execute(
            "SELECT id FROM archive_items WHERE path = 'next.jpg'"
        ).fetchone()
        assert next_row is not None and int(next_row["id"]) > 100

    # 2. Fault-injection: broken FK in staging_journal aborts v1->v2 cleanly, preserving v1 intact.
    bad_fk_db = tmp_path / "bad_fk_v1.db"
    raw_bad = sqlite3.connect(bad_fk_db)
    raw_bad.executescript(_V1_MIGRATION_TEST_SQL)
    raw_bad.execute("PRAGMA foreign_keys = OFF;")
    raw_bad.execute(
        """
        INSERT INTO staging_journal (
            item_id, item_type, source_path, current_path, original_sha256,
            execution_state, plan_token, created_at, updated_at
        ) VALUES (
            'orphan-item', 'MEDIA', '/inbox/a.jpg', '/needs_date/a.jpg', 'e' || '0',
            'NEEDS_DATE', 'missing-plan-token', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'
        )
        """
    )
    raw_bad.commit()
    raw_bad.close()

    with pytest.raises((RuntimeError, sqlite3.IntegrityError)):
        LibraryDB(bad_fk_db).connect()

    verify_conn = sqlite3.connect(bad_fk_db)
    assert int(verify_conn.execute("SELECT schema_version FROM index_metadata").fetchone()[0]) == 1
    assert (
        verify_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='preference_memory'"
        ).fetchone()
        is None
    )
    verify_conn.close()

    # 3. Fault-injection: exception mid-migration rolls back dropped table & preserves v1 rows.
    mid_fail_db = tmp_path / "mid_fail_v1.db"
    raw_mid = sqlite3.connect(mid_fail_db)
    raw_mid.executescript(_V1_MIGRATION_TEST_SQL)
    raw_mid.execute(
        """
        INSERT INTO archive_items (
            id, path, media_type, format_ext, size, mtime,
            original_sha256, date_precision, date_source, updated_at
        ) VALUES (
            7, 'survivor.jpg', 'photo', '.jpg', 10, 10,
            'f' || '0', 'exact', 'internal_exif', '2026-12-01T00:00:00Z'
        )
        """
    )
    raw_mid.commit()
    raw_mid.close()

    import photo_library_agent.db.schema as schema_mod

    orig_apply = schema_mod._apply_v1_to_v2_steps

    def _boom_after_steps(conn: sqlite3.Connection) -> None:
        orig_apply(conn)
        raise OSError("simulated crash before commit")

    monkeypatch.setattr(schema_mod, "_apply_v1_to_v2_steps", _boom_after_steps)
    with pytest.raises(OSError, match="simulated crash before commit"):
        LibraryDB(mid_fail_db).connect()

    monkeypatch.undo()
    verify_mid = sqlite3.connect(mid_fail_db)
    assert int(verify_mid.execute("SELECT schema_version FROM index_metadata").fetchone()[0]) == 1
    assert (
        verify_mid.execute("SELECT path FROM archive_items WHERE id = 7").fetchone()[0]
        == "survivor.jpg"
    )
    verify_mid.close()
