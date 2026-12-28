# ADR-001: SQLite (Stdlib) + WAL Mode for Library Index, Folder Cursors & Staging Journal

- **Status:** `ACCEPTED`
- **Date:** `2026-12-17`
- **Deciders:** Stakeholder + Architecture Phase
- **Related Specs:** [prd.md §4 FR-1](../../requirements/prd.md#fr-1-ingestion--incremental-read-only-archive-indexing), [domain_rules.md §7](../../requirements/domain_rules.md#7-execution-atomicity-non-overwriting-moves-guardrails--crash-recovery), `DEC-004`, `DEC-005`, `DEC-026`, `DEC-028`, `DEC-037`

---

## 1. Context

The system must persist:
1. A read-only incremental **Library Index** of 100,000+ existing `<ARCHIVE_ROOT>` items (`archive_items`), folder-level monotonic counters/anchors (`folder_cursors`), and index versioning (`index_metadata`).
2. Crash-safe execution state (`staging_journal`), single-use `DryRunPlan` snapshots (`dry_run_plans`), and M1.2 calibrated thresholds (`preference_memory`).
3. Hardware & performance constraints: **Apple M1 with 8 GB Unified Memory**, initial 100k scan `<= 15 min`, incremental re-scan `<= 30s`, peak RSS `<= 1.5 GB` (`NFR-1`).
4. Sync isolation (`DEC-005`): the database MUST reside strictly outside `<ARCHIVE_ROOT>` (inside `<DATA_ROOT>` / `<STAGING_ROOT>` state directory) so Google Photos never syncs `.db` / `-wal` / `-shm` files.

---

## 2. Decision

Use **Python stdlib `sqlite3`** backed by a single local SQLite database file (`library.db`) configured with:
- `PRAGMA journal_mode = WAL;`
- `PRAGMA synchronous = NORMAL;` (with explicit `BEGIN IMMEDIATE` transactions on Stage 8 state transitions and `FULL` checkpoint on batch end)
- `PRAGMA foreign_keys = ON;`
- `PRAGMA busy_timeout = 5000;`
- `PRAGMA temp_store = MEMORY;` and bounded `PRAGMA cache_size = -32768;` (~32 MB page cache cap to protect 8 GB RAM budget)
- Hand-written, forward-only SQL schema migrations tracked via `index_metadata.schema_version` (no heavy ORM like SQLAlchemy or Alembic).

*(Note: M1.2 `Preference Memory` keys live in table `preference_memory` added via forward-only migration `schema_version = 2` in M1.2, which also atomically rebuilds `archive_items` and `staging_journal` inside `BEGIN IMMEDIATE` to add `'manual_mtime'` [`CR-001` / `DEC-054`] to `CHECK (date_source IN ...)` while keeping `schema_version = 1` strictly focused on the 5 M1.1 tables and nullable `perceptual_hash` columns ready for zero-rewrite backfill.)*

---

## 3. Options Considered

| Option | Pros | Cons | Verdict |
| :--- | :--- | :--- | :--- |
| **A. Native `sqlite3` (stdlib) + single `LibraryDB` store** | Zero external dependency, minimal RAM overhead (~32 MB cache), full control over `BEGIN IMMEDIATE` across `staging_journal` + `archive_items` + `folder_cursors` in one `transaction()` helper; trivial `mypy` typing via DTOs. | Requires explicit SQL queries and lightweight migration runner. | **Selected** |
| **B. SQLAlchemy / SQLModel ORM** | Familiar declarative models and Alembic migrations. | Significant object hydration overhead across 100k+ rows (hurts `<= 1.5 GB` RSS and `< 30s` rescan), slower bulk upserts, extra dependency complexity. | Rejected |
| **C. Flat JSON / Parquet files + separate journal** | Human-readable. | No ACID crash guarantees for `PRE_HASH_SAVED → STAGED_METADATA_WRITTEN → ARCHIVED`, poor random hash lookup (`O(N)` vs `O(1)` B-tree index), risky partial writes. | Rejected |

---

## 4. Consequences

### Positive
- **ACID Crash Recovery:** `staging_journal` and `archive_items` share a single transaction boundary when committing `ARCHIVED` (`archive_items` upsert + `folder_cursors` monotonic update + `index_metadata.index_version += 1` + `staging_journal` update happen atomically in one SQLite commit).
- **Fast 100k Lookups:** B-tree indexes on `original_sha256`, `post_edit_sha256`, `pixel_hash`, `content_identifier`, and `path` give sub-millisecond `byte_exact` / `pixel_exact` / Live Photo lookup during ingestion without loading 100k records into Python RAM.
- **Minimal Footprint:** Streaming cursors and batched transactions keep SQLite memory under 64 MB inside the `<= 1.5 GB` RSS budget.

### Negative / Trade-offs
- **Single-Writer Serialization:** SQLite allows one active writer at a time. Already enforced at process level by `<STAGING_ROOT>/.agent.lock` (`flock`), and `BEGIN IMMEDIATE` + `busy_timeout=5000` prevents lock errors between Stage 8 worker threads and the main DB writer (all DB writes run on a single dedicated writer thread/connection).
- **In-Process `perceptual_hash` Hamming Search (M1.2):** SQLite does not have a built-in native Hamming-distance index over `64-bit` integers. At 100k rows, projecting `(id, perceptual_hash, format_ext, exif_make, exif_model, width, height, resolved_timestamp)` for images into a compact in-memory NumPy `uint64` + metadata table (~5–6 MB for 100k items) yields `< 5 ms` exact chunked Hamming matching while preserving `DEC-051` archived-`RAW` exemption and M1.2 `RAW+JPEG` date matching—documented in `ADR-004`.
