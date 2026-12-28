"""Forward-only SQLite DDL migrations (schema_version = 2, strictly 6 tables)."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 2

_DATE_SOURCE_CHECK = (
    "'internal_exif', 'container_tag', 'internal_xmp', 'sidecar_xmp', "
    "'filename_parsed', 'inherited_raw', 'manual_exact', 'manual_mtime', "
    "'manual_shift', 'manual_tz', 'manual_approx', 'archive_path'"
)


def _archive_items_ddl(table_name: str = "archive_items") -> str:
    return f"""
CREATE TABLE IF NOT EXISTS {table_name} (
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
    date_source TEXT CHECK (date_source IN ({_DATE_SOURCE_CHECK})),
    approx_bucket TEXT CHECK (approx_bucket IN (
        'm1_default', 'morning', 'midday', 'sunset', 'evening', 'night'
    )),
    resolved_timestamp TEXT,
    counter_seq INTEGER,
    is_unreadable INTEGER NOT NULL DEFAULT 0,
    error_note TEXT,
    updated_at TEXT NOT NULL
)
"""


def _staging_journal_ddl(table_name: str = "staging_journal") -> str:
    return f"""
CREATE TABLE IF NOT EXISTS {table_name} (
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
    date_source TEXT CHECK (date_source IN ({_DATE_SOURCE_CHECK})),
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
)
"""


_ARCHIVE_INDEX_DDLS = (
    "CREATE INDEX IF NOT EXISTS idx_archive_orig_sha ON archive_items(original_sha256)",
    "CREATE INDEX IF NOT EXISTS idx_archive_post_sha "
    "ON archive_items(post_edit_sha256) WHERE post_edit_sha256 IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_archive_pixel "
    "ON archive_items(pixel_hash) WHERE pixel_hash IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_archive_cid "
    "ON archive_items(content_identifier) WHERE content_identifier IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_archive_precision_ts "
    "ON archive_items(date_precision, resolved_timestamp)",
)

_JOURNAL_INDEX_DDLS = (
    "CREATE INDEX IF NOT EXISTS idx_journal_state ON staging_journal(execution_state)",
    "CREATE INDEX IF NOT EXISTS idx_journal_batch "
    "ON staging_journal(needs_date_batch_id) WHERE needs_date_batch_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_journal_plan "
    "ON staging_journal(plan_token) WHERE plan_token IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_journal_orig_sha ON staging_journal(original_sha256)",
    "CREATE INDEX IF NOT EXISTS idx_journal_pixel "
    "ON staging_journal(pixel_hash) WHERE pixel_hash IS NOT NULL",
)

_PREFERENCE_MEMORY_DDL = """
CREATE TABLE IF NOT EXISTS preference_memory (
    key TEXT PRIMARY KEY CHECK (key IN (
        'blur_laplacian_threshold',
        'exposure_clip_ratio',
        'variant_similarity_threshold',
        'burst_similarity_threshold'
    )),
    value REAL NOT NULL CHECK (typeof(value) IN ('real', 'integer')),
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL CHECK (updated_by IN ('default', 'cli', 'agent_confirmed'))
)
"""

_SCHEMA_V2_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS index_metadata (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        schema_version INTEGER NOT NULL,
        index_version INTEGER NOT NULL DEFAULT 0,
        perceptual_hash_algo_version TEXT NOT NULL DEFAULT 'phash_dct64_v1',
        last_scan_at TEXT
    )
    """,
    """
    INSERT OR IGNORE INTO index_metadata (
        id, schema_version, index_version, perceptual_hash_algo_version
    )
    VALUES (1, 2, 0, 'phash_dct64_v1')
    """,
    _archive_items_ddl("archive_items"),
    *_ARCHIVE_INDEX_DDLS,
    """
    CREATE TABLE IF NOT EXISTS folder_cursors (
        folder_key TEXT PRIMARY KEY,
        anchor_date TEXT NOT NULL,
        anchor_time TEXT NOT NULL,
        max_counter_seq INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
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
    )
    """,
    _staging_journal_ddl("staging_journal"),
    *_JOURNAL_INDEX_DDLS,
    _PREFERENCE_MEMORY_DDL,
)


def _apply_v1_to_v2_steps(conn: sqlite3.Connection) -> None:
    """Execute v1 -> v2 DDL & table rebuild steps inside an active BEGIN IMMEDIATE transaction."""
    seq_row = (
        conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'archive_items'").fetchone()
        if (
            conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
            ).fetchone()
            is not None
        )
        else None
    )
    old_seq = int(seq_row[0]) if seq_row is not None else 0

    conn.execute(_PREFERENCE_MEMORY_DDL)

    conn.execute(_archive_items_ddl("archive_items__new"))
    conn.execute(
        """
        INSERT INTO archive_items__new (
            id, path, media_type, format_ext, size, mtime, width, height,
            original_sha256, post_edit_sha256, xmp_sha256, pixel_hash, perceptual_hash,
            exif_make, exif_model, exif_completeness_score, content_identifier,
            original_exif_date, date_precision, date_source, approx_bucket,
            resolved_timestamp, counter_seq, is_unreadable, error_note, updated_at
        )
        SELECT
            id, path, media_type, format_ext, size, mtime, width, height,
            original_sha256, post_edit_sha256, xmp_sha256, pixel_hash, perceptual_hash,
            exif_make, exif_model, exif_completeness_score, content_identifier,
            original_exif_date, date_precision, date_source, approx_bucket,
            resolved_timestamp, counter_seq, is_unreadable, error_note, updated_at
        FROM archive_items
        """
    )
    conn.execute("DROP TABLE archive_items")
    conn.execute("ALTER TABLE archive_items__new RENAME TO archive_items")
    for idx_sql in _ARCHIVE_INDEX_DDLS:
        conn.execute(idx_sql)

    if old_seq > 0:
        max_row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM archive_items").fetchone()
        new_max = int(max_row[0]) if max_row is not None else 0
        target_seq = max(old_seq, new_max)
        cur = conn.execute(
            "UPDATE sqlite_sequence SET seq = ? WHERE name = 'archive_items'", (target_seq,)
        )
        if cur.rowcount == 0:
            conn.execute(
                "INSERT INTO sqlite_sequence (name, seq) VALUES ('archive_items', ?)",
                (target_seq,),
            )

    conn.execute(_staging_journal_ddl("staging_journal__new"))
    conn.execute(
        """
        INSERT INTO staging_journal__new (
            item_id, item_type, needs_date_batch_id, source_path, current_path, file_size,
            staged_tmp_path, staged_xmp_tmp_path, target_path, xmp_source_path,
            xmp_target_path, media_target_placed, original_inbox_folder,
            anomaly_reasons_json, pre_1995_confirmed, richer_exif_for_phase2,
            original_sha256, post_edit_sha256, original_xmp_sha256, post_edit_xmp_sha256,
            pixel_hash, perceptual_hash, width, height, exif_make, exif_model,
            exif_completeness_score, content_identifier, original_exif_date,
            date_precision, date_source, approx_bucket, resolved_timestamp, counter_seq,
            prior_execution_state, rollback_snapshot, execution_state, planned_action,
            plan_token, created_at, updated_at
        )
        SELECT
            item_id, item_type, needs_date_batch_id, source_path, current_path, file_size,
            staged_tmp_path, staged_xmp_tmp_path, target_path, xmp_source_path,
            xmp_target_path, media_target_placed, original_inbox_folder,
            anomaly_reasons_json, pre_1995_confirmed, richer_exif_for_phase2,
            original_sha256, post_edit_sha256, original_xmp_sha256, post_edit_xmp_sha256,
            pixel_hash, perceptual_hash, width, height, exif_make, exif_model,
            exif_completeness_score, content_identifier, original_exif_date,
            date_precision, date_source, approx_bucket, resolved_timestamp, counter_seq,
            prior_execution_state, rollback_snapshot, execution_state, planned_action,
            plan_token, created_at, updated_at
        FROM staging_journal
        """
    )
    conn.execute("DROP TABLE staging_journal")
    conn.execute("ALTER TABLE staging_journal__new RENAME TO staging_journal")
    for idx_sql in _JOURNAL_INDEX_DDLS:
        conn.execute(idx_sql)

    fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
    if fk_errors:
        raise RuntimeError(f"Foreign key violation after v1 -> v2 migration: {fk_errors}")

    conn.execute("UPDATE index_metadata SET schema_version = 2 WHERE id = 1")


def ensure_schema(conn: sqlite3.Connection) -> int:
    """Apply forward-only schema migrations up to schema_version = 2 atomically."""
    # Fast read check first when already at schema_version = 2.
    meta_table = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'index_metadata'"
    ).fetchone()
    if meta_table is not None:
        meta_row = conn.execute("SELECT schema_version FROM index_metadata WHERE id = 1").fetchone()
        if meta_row is not None:
            ver = int(meta_row[0])
            if ver == SCHEMA_VERSION:
                return SCHEMA_VERSION
            if ver > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Unsupported database schema_version={ver}; supported up to v{SCHEMA_VERSION}."
                )
            if ver < 1:
                raise RuntimeError(f"Invalid schema_version={ver} < 1.")

    conn.execute("BEGIN IMMEDIATE;")
    try:
        locked_table = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'index_metadata'"
        ).fetchone()
        if locked_table is None:
            for stmt in _SCHEMA_V2_STATEMENTS:
                conn.execute(stmt)
            conn.execute("COMMIT;")
            return SCHEMA_VERSION

        locked_row = conn.execute(
            "SELECT schema_version FROM index_metadata WHERE id = 1"
        ).fetchone()
        if locked_row is None:
            for stmt in _SCHEMA_V2_STATEMENTS:
                conn.execute(stmt)
            conn.execute("COMMIT;")
            return SCHEMA_VERSION

        current_version = int(locked_row[0])
        if current_version == SCHEMA_VERSION:
            conn.execute("COMMIT;")
            return SCHEMA_VERSION
        if current_version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Unsupported database schema_version={current_version}; "
                f"supported up to v{SCHEMA_VERSION}."
            )
        if current_version < 1:
            raise RuntimeError(f"Invalid schema_version={current_version} < 1.")

        _apply_v1_to_v2_steps(conn)
        conn.execute("COMMIT;")
        return SCHEMA_VERSION
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
