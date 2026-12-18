"""Forward-only SQLite DDL migrations (M1.1 schema_version = 1, strictly 5 tables)."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 1

SCHEMA_V1_SQL = """
CREATE TABLE IF NOT EXISTS index_metadata (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    schema_version INTEGER NOT NULL,
    index_version INTEGER NOT NULL DEFAULT 0,
    perceptual_hash_algo_version TEXT NOT NULL DEFAULT 'phash_dct64_v1',
    last_scan_at TEXT
);

INSERT OR IGNORE INTO index_metadata (
    id, schema_version, index_version, perceptual_hash_algo_version
)
VALUES (1, 1, 0, 'phash_dct64_v1');

CREATE TABLE IF NOT EXISTS archive_items (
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

CREATE INDEX IF NOT EXISTS idx_archive_orig_sha
    ON archive_items(original_sha256);
CREATE INDEX IF NOT EXISTS idx_archive_post_sha
    ON archive_items(post_edit_sha256) WHERE post_edit_sha256 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_archive_pixel
    ON archive_items(pixel_hash) WHERE pixel_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_archive_cid
    ON archive_items(content_identifier) WHERE content_identifier IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_archive_precision_ts
    ON archive_items(date_precision, resolved_timestamp);

CREATE TABLE IF NOT EXISTS folder_cursors (
    folder_key TEXT PRIMARY KEY,
    anchor_date TEXT NOT NULL,
    anchor_time TEXT NOT NULL,
    max_counter_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dry_run_plans (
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

CREATE TABLE IF NOT EXISTS staging_journal (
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

CREATE INDEX IF NOT EXISTS idx_journal_state
    ON staging_journal(execution_state);
CREATE INDEX IF NOT EXISTS idx_journal_batch
    ON staging_journal(needs_date_batch_id) WHERE needs_date_batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_journal_plan
    ON staging_journal(plan_token) WHERE plan_token IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_journal_orig_sha
    ON staging_journal(original_sha256);
CREATE INDEX IF NOT EXISTS idx_journal_pixel
    ON staging_journal(pixel_hash) WHERE pixel_hash IS NOT NULL;
"""


def ensure_schema(conn: sqlite3.Connection) -> int:
    """Apply M1.1 schema v1 idempotently and verify schema_version."""
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'index_metadata'"
    ).fetchone()
    if row is None:
        conn.executescript(SCHEMA_V1_SQL)
        return SCHEMA_VERSION

    meta_row = conn.execute("SELECT schema_version FROM index_metadata WHERE id = 1").fetchone()
    if meta_row is None:
        conn.executescript(SCHEMA_V1_SQL)
        return SCHEMA_VERSION

    current_version = int(meta_row[0])
    if current_version > SCHEMA_VERSION:
        raise RuntimeError(
            f"Unsupported database schema_version={current_version}; "
            f"M1.1 supports v{SCHEMA_VERSION}."
        )
    if current_version < SCHEMA_VERSION:
        raise RuntimeError(f"Invalid schema_version={current_version} < {SCHEMA_VERSION}.")
    return current_version
