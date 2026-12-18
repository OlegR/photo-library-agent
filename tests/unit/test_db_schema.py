"""Unit tests for LibraryDB schema_version = 1, WAL PRAGMAs, and transactions."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from photo_library_agent.contracts import ArchiveItemRecord
from photo_library_agent.db import SCHEMA_VERSION, LibraryDB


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


def test_schema_v1_creates_strictly_five_tables_and_pragmas(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "library.db"
    with LibraryDB(db_path) as db:
        meta = db.get_index_metadata()
        assert meta.schema_version == SCHEMA_VERSION == 1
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
        }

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
