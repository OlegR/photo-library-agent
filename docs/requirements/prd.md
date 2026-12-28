# Product Requirements Document (PRD): Photo Library Organizer Agent

**Status:** v1.0 (Baselined via Audit Stop Rules)  
**Target Environment:** macOS (Apple Silicon), Local-First  
**Scale Target:** 100,000+ existing archive items (2008–present) + ongoing multi-source imports

---

## 1. Problem Statement & Vision

Managing a multi-decade personal photo and video library (~100,000 files across family smartphones, external sources like friends/holidays/social media, legacy cameras, and digitized 8mm film) currently relies on a fragile, manual ingestion workflow:
1. **Manual Staging & Metadata Fixes:** Photos/videos from multiple family devices and external sources are dumped into one folder; external/social-media files often have stripped or wrong timestamps (`1970`, camera clock drift, web chaos) that must be fixed manually while the event date is still fresh in memory.
2. **Manual Tooling Steps:** Sorting into folders and batch renaming currently require multi-step manual runs in XnView (`Import and Sort` → `Batch Rename`), followed by manual inspection for duplicates and screenshots.
3. **Google Photos Sync Pollution:** Because `<ARCHIVE_ROOT>` auto-syncs to Google Photos immediately, any duplicates, screenshots, or bad shots imported into `<ARCHIVE_ROOT>` are uploaded to Google Photos before manual cleanup can remove them.
4. **Metadata Fragility:** File creation/modification timestamps and EXIF tags are frequently lost or corrupted during copying, backups, and messenger transfers.

**Vision:** Build a **local-first, privacy-preserving AI Agent** that completely replaces manual ingestion into the existing archive—handling pre-sync filtering, deduplication against the existing catalog, date anomaly detection/correction, and deterministic chronological filing—while keeping the user in full control via `Dry-Run` previews and explicit confirmations.

---

## 2. Goals & Non-Goals

### Goals
- **G1 — Reliable Chronological Archiving:** Organize photos and videos into precision-matched folders (`<YYYY>/<MM Місяць>/<YYYY-MM-DD>/`, `<YYYY>/<MM Місяць>/`, `<YYYY>/`) with canonical timestamp/counter filenames so chronological order survives metadata loss.
- **G2 — Nuanced Deduplication & Best-Shot Selection:** Detect byte-exact, pixel-exact (metadata-divergent), and global resized/edited variant duplicates; quarantine Live Photo `.mov` and paired `RAW` files; group active-batch burst sequences and recommend the best frame (M1.2).
- **G3 — Quality & Clutter Curation:** Separate screenshots/receipts/memes (safe OS-tag/PNG rules in M1.1, VLM-enhanced in M1.2, cascading to paired companions) and flag technically degraded or badly framed shots (M1.2) into global review queues before Google Photos sync.
- **G4 — Assisted Date Resolution & Anomaly Protection:** Catch missing/corrupted/epoch (`1970`) and camera-drift timestamps; auto-parse valid filename dates; resolve ambiguous items via `_needs_date/` (`confirm_existing`, `clock_shift`, `tz_retag`, `assign_date`/`approx`) with lossless metadata write-back and daytime-to-evening approximate ordering.
- **G5 — Safe, Auditable Execution:** Enforce mandatory `Dry-Run` previews with snapshot staleness checks, explicit all-or-nothing confirmation before any mutation, non-overwriting crash-safe staged atomic transitions, and zero irreversible deletions.
- **G6 — Portfolio-Grade Engineering:** Clean layered architecture (`UI → Agent/Executor → Guardrails/Permissions → Tools Facade/Sandbox → Local LLM/VLM`), measurable evaluation benchmarks, and living specifications.

### Non-Goals (Phase 1 Scope)
- **NG1 — Replacing Google Photos for Daily Browsing:** Users sync the clean `<ARCHIVE_ROOT>` to Google Photos for viewing/search (local semantic search is deferred to Phase 3).
- **NG2 — Cloud LLM Inference on Personal Photos:** All media AI inference runs locally on macOS (`DEC-001`).
- **NG3 — Irreversible File Deletion:** Never permanently delete user media (`DEC-003`).
- **NG4 — Modifying Historical `<ARCHIVE_ROOT>` Files:** Existing `<ARCHIVE_ROOT>` files are strictly read-only during Phase 1 (`DEC-004`, `DEC-035`); historical cleanup and pre-1995 analog scan workflows are deferred to Phase 2 (`DEC-011`, `DEC-018`).
- **NG5 — GUI / Two-Way Review Promotion / Full EXIF `Batch Undo` / Excluded Formats in Phase 1:** Phase 1 ships as `CLI + Headless Core API` (`DEC-013`); visual GUI, two-way `_review/*` promotion (`DEC-020`), automated EXIF rollback (`Batch Undo`, `DEC-015`), and excluded formats (`.webp`, `.gif`, `.mts`, `.mkv`, `.raf`, etc., `DEC-025`, `DEC-031`) are deferred/excluded.

---

## 3. Target User & Operating Model

- **Primary User:** Library owner managing an existing 100k+ item family archive on macOS, replacing manual XnView ingestion (`_inbox/` → `<ARCHIVE_ROOT>`) immediately via usable Agile milestones.
- **Sync Boundary:** `<ARCHIVE_ROOT>` (watched by Google Photos auto-sync) receives **only** processed, deduplicated, properly named media; `<STAGING_ROOT>` (`_inbox/`, `_needs_date/`, `_review/`) lives outside `<ARCHIVE_ROOT>` so quarantined files are never synced (`DEC-005`).
- **Interface Model (Phase 1):** **Headless Core API + CLI** (`DEC-013`), delivering deterministic `Guardrails` and typed Core API contracts in **M1.1**, and adding the natural-language `Agent/Executor` + `Episodic Preference Memory` in **M1.2**:
  - `IndexStats`: `(total_files, new_indexed, skipped_unchanged, pruned_deleted, corrupt_logged, duration_sec, index_version)`
  - `DryRunPlan`: `(plan_token, created_at, expires_at, index_version, source_scope, archive_actions[], review_actions[], needs_date_actions[], cleanup_actions[], warnings[])`
  - `NeedsDateBatch`: `(needs_date_batch_id, filter_criteria, items[{item_id, source_path, current_path, xmp_source_path, original_inbox_folder, anomaly_reasons[], camera, current_timestamp, date_source, candidate_hints}])`
  - `ExecutionResult`: `(plan_token, status, archived_count, quarantined_count, needs_date_count, unlinked_junk_count, error_isolated_count, errors[])`
  - `ProgressEvent`: `(stage, processed_count, total_count, current_item, message)`

---

## 4. Functional Requirements

### FR-1: Ingestion & Incremental Read-Only Archive Indexing
- Maintain a **read-only incremental persistent Library Index** organized into four logical entities:
  1. **`archive_items`:** `path`, `size`, `mtime`, `width`, `height`, `original_sha256`, `post_edit_sha256`, `xmp_sha256`, `pixel_hash` (standard decoded images only; RAW Bayer demosaic skipped per `DEC-028`), `perceptual_hash` (`64-bit perceptual_hash` for M1.2 images only, using embedded JPEG preview for RAW), `exif_make`, `exif_model`, `content_identifier` (`Apple:ContentIdentifier` / `QuickTime:ContentIdentifier`), `original_exif_date`, `date_precision` (`exact` | `filename_parsed` | `shifted_clock` | `day_approx` | `month_approx` | `year_approx` | `legacy_unparsed`), `date_source` (`internal_exif` | `container_tag` | `internal_xmp` | `sidecar_xmp` | `filename_parsed` | `inherited_raw` | `manual_exact` | `manual_mtime` | `manual_shift` | `manual_tz` | `manual_approx` | `archive_path` | `NULL`), `approx_bucket` (`m1_default` | `morning` | `midday` | `sunset` | `evening` | `night` | `NULL`), `resolved_timestamp`, `counter_seq`.
  2. **`folder_cursors`:** `folder_key` (`YYYY` or `YYYY-MM`), `anchor_date`, `anchor_time`, `max_counter_seq` (monotonic folder-level state; `max_counter_seq` initialized from all matched supported media counter filenames regardless of EXIF, `anchor_date/time` derived from in-range timestamps only, so external deletion in `<ARCHIVE_ROOT>` never rolls counters or cursors backwards).
  3. **`staging_journal`:** `item_id`, `item_type` (`MEDIA` | `STANDALONE_XMP`), `needs_date_batch_id`, `source_path`, `current_path`, `staged_tmp_path`, `staged_xmp_tmp_path`, `target_path`, `xmp_source_path`, `xmp_target_path`, `original_inbox_folder`, `anomaly_reasons[]`, `pre_1995_confirmed`, `richer_exif_for_phase2`, `original_sha256`, `post_edit_sha256`, `xmp_sha256`, `pixel_hash`, `perceptual_hash`, `width`, `height`, `exif_make`, `exif_model`, `content_identifier`, `original_exif_date`, `date_precision`, `date_source` (`internal_exif` | `container_tag` | `internal_xmp` | `sidecar_xmp` | `filename_parsed` | `inherited_raw` | `manual_exact` | `manual_mtime` | `manual_shift` | `manual_tz` | `manual_approx` | `archive_path` | `NULL`), `approx_bucket`, `resolved_timestamp`, `counter_seq`, `prior_execution_state`, `rollback_snapshot`, `execution_state` (`PLANNED` | `PRE_HASH_SAVED` | `STAGED_METADATA_WRITTEN` | `ARCHIVED` | `QUARANTINED` | `NEEDS_DATE`), `planned_action` (`ARCHIVE` | `QUARANTINE` | `NEEDS_DATE`), `plan_token`.
  4. **`index_metadata`:** `index_version` (monotonically incremented on archive scan or committed Stage 8 archival), `perceptual_hash_algo_version` (pinned M1.2 hash algorithm identifier/version locked in Architecture ADR before backfill), `last_scan_at`.
- Derive `date_precision`, `date_source`, `resolved_timestamp`, `counter_seq`, and `folder_cursors` deterministically from canonical archive **supported media** paths during initial and incremental `<ARCHIVE_ROOT>` scans (`UC-10`, pulling `max_counter_seq = max(persisted, scanned)` monotonically without ever decrementing on external deletion): canonical day paths (`<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>)(?:_\d{2,})?.<ext>`) default to `date_precision = exact`, `date_source = archive_path` (unless already recorded with finer provenance); canonical counter paths (`^<YYYY-MM> \((\d+)\)(?:_\d{2,})?$` → `month_approx`, `^<YYYY> \((\d+)\)(?:_\d{2,})?$` → `year_approx`, ignoring `.xmp`/non-media files) set `date_source = archive_path`; non-canonical paths map to `legacy_unparsed` (`date_source = archive_path`). Index paired `<canonical_stem>.<ext>.xmp` via `xmp_sha256` on parent rows (set `xmp_sha256 = NULL` when incoming self-contained `.xmp` moves to `_review/unsupported/`, and log/ignore unattached `.xmp` inside `<ARCHIVE_ROOT>` read-only). Log unreadable `<ARCHIVE_ROOT>` files (`pixel_hash = NULL`, `width = NULL`, `original_sha256 = sha256`, `post_edit_sha256 = NULL`) without aborting, prune stale rows on deleted archive files, and execute **Crash-Reconcile First** before any archive index scan (`domain_rules.md §7`).
- **M1.2 Incremental Backfill (`DEC-028`):** Compute `64-bit perceptual_hash` incrementally on existing `<ARCHIVE_ROOT>` images when M1.2 activates (leaving `perceptual_hash = NULL` on valid `RAW` containers whose embedded JPEG preview is *absent* without flagging them corrupt; isolating corrupted/undecodable previews cleanly), without re-computing `sha256` or `pixel_hash`.
- Scan `<STAGING_ROOT>/_inbox/` verifying magic-bytes against extensions (`DEC-046`), binding paired `.xmp` sidecars (`DEC-029`), queuing OS junk (`.DS_Store`, `._*`, `Thumbs.db`) for post-batch `unlink` (`DEC-044`), and planning malformed `.xmp`/unreadable/decoding-failed files (+ bound `.xmp`) → `_review/corrupted/` and excluded/disguised/extension-mismatched/unsupported files (+ bound `.xmp`) → `_review/unsupported/`.

### FR-2: Date Extraction, Anomaly Detection & Filename Standardization
- Resolve capture timestamps via EXIF/container/paired-`.xmp` tags (`XMP:DateCreated` only when internal tags absent per `DEC-040`, with video UTC & wall-clock `.xmp` timezone priority `DEC-021`, `DEC-043`) and auto-parse unambiguous calendar-valid filename timestamps when EXIF is absent (`DEC-019`, localizing naive video filename wall-clock times without shifting local hour).
- Validate every timestamp using **two-tier anomaly detection** (Tier 1 hard epoch/invalid bounds + deterministic Tier 2 batch-outlier/timezone-drift/web-chaos checks per [domain_rules.md §4.2](domain_rules.md#42-two-tier-timestamp-anomaly-detection) and `DEC-038`).
- Compute precision-matched target paths (`<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>).<ext>`, `<YYYY>/<MM Місяць>/<YYYY-MM> (<NNNN>).<ext>`, `<YYYY>/<YYYY> (<NNNN>).<ext>`, and `<canonical_stem>.<ext>.xmp` for archived sidecars per `DEC-029`), checking collisions against both batch targets and existing `<ARCHIVE_ROOT>` files and assigning final counters/synthetic timestamps after Stage 7 filtering.

### FR-3: Companion, Duplicate & Variant Detection
- Detect `byte_exact` and `pixel_exact` duplicates across `<ARCHIVE_ROOT>`, `_inbox/`, and `_needs_date/` (`DEC-034`, split across Stage 2 and Stage 5a) → `_review/duplicates/` (retaining `<ARCHIVE_ROOT>` untouched per `DEC-004`).
- Quarantine Apple Live Photo `.mov` companions and paired camera `RAW` files (`RAW+JPEG` and ProRAW `.dng+.heic/.heif`, plus bound `.xmp` sidecars) into `_review/variants/` (after Stage 3 clutter filtering & screenshot companion cascade so `screenshots > variants`): strictly **same source folder + identical base stem** in **M1.1** (including Tier-1-guarded EXIF date inheritance onto an undated paired still photo per `DEC-045`, scoped to active batch selection during `NeedsDateBatch` re-entry), expanding in **M1.2** to cross-folder and `<ARCHIVE_ROOT>` matching with embedded-preview `64-bit perceptual_hash` (`DEC-016`, `DEC-029`, `DEC-033`, `DEC-035`, `DEC-045`).
- **M1.2:** Detect resized, re-encoded, and edited image variants symmetrically across `<ARCHIVE_ROOT>`, `_needs_date/`, and all active batch items (outside-burst, individual burst frames, and Tier 1/2 `_inbox/` items—deferring Tier 1/2 ↔ dated `_inbox/` checks until `Step 6b` and excluding **only** pairs inside the **same** `Step 6a` burst cluster) regardless of capture date (`DEC-023`, `DEC-041`: `(HEIC == PNG == TIFF) > JPEG > RAW`), so `0.90` variants never swallow `0.92` bursts, individual matched frames route to `_review/variants/` (`DEC-041`), and incoming still photos matching historical `<ARCHIVE_ROOT>` `RAW` pairs remain exempt per `DEC-035` & `DEC-051`.

### FR-4: Burst Grouping & Best-Shot Selection (M1.2)
- Group consecutive exact-clock photos (`exact`, `filename_parsed`, `shifted_clock`—never synthetic `approx` dates or `manual_mtime` save-time resolutions; ordered deterministically by `(normalized_capture_ts, SubSecTimeOriginal_or_0, natural_filename)`; including standalone `RAW` via preview) strictly **within the active batch** (`DEC-041`) by `(Make, Model)` (or `"unknown_device"` + orientation-normalized `long_edge x short_edge`) where consecutive frames lie within `<= 5s` (incl. across midnight) with pairwise consecutive `64-bit perceptual_hash` similarity `>= burst_similarity_threshold`.
- Score surviving unmatched candidates (`>= 2` after Step 6b global variant removal) via sharpness/exposure + local VLM assessment (with deterministic fallback tie-breaker `domain_rules.md §5.2`).
- Recommend 1 keeper (`recommended_keeper`) into `<ARCHIVE_ROOT>` (or archive directly if 1 unmatched frame remains after Step 6b) and plan remaining `N-1` frames → `_review/bursts/` (`DEC-017`, `DEC-041`).

### FR-5: Quality & Clutter Filtering
- **M1.1 + M1.2:** Quarantine screenshots (`_review/screenshots/`) using explicit OS tags/prefixes & non-camera `.png` mobile/desktop/Retina screen dimensions in M1.1 (`DEC-024`, `DEC-033`), and local VLM classification (screenshots, camera-photographed device/monitor screens `photo_of_screen`, receipts, documents, memes) in M1.2, cascading any active companion `.mov`/`RAW` directly to `_review/screenshots/`.
- **M1.2:** Detect blurry, severely under/overexposed, and poorly framed photos (e.g., cut-off heads, pocket shots) → `_review/low_quality/`. For standalone `RAW`, evaluate `bad_framing` via embedded JPEG preview and evaluate `blur`/`exposure` only when embedded preview has `longest_edge >= 1024px` (`DEC-049`).

### FR-6: Date Correction, Lossless Metadata Write-Back & Approximate Ordering (`_needs_date/`)
- Group items into interactive `NeedsDateBatch` sets (`--batch-id`, `--folder`, `--camera`, `--reason`, `--ids`), surfacing `original_inbox_folder`, `anomaly_reasons[]`, `camera`, `current_timestamp`, `mtime`, neighboring timestamps, plus M1.2 VLM visual cues. Support `assign_date`, `assign_approx`, `use_mtime` (`--use-mtime`, accepting verified filesystem `mtime` per `CR-001` / `DEC-054`), `clock_shift (Δt)`, `tz_retag` (preserving local wall-clock time while updating offset + UTC container tags per `DEC-052`), and `confirm_existing` (`+ --confirm-pre-1995`, enforcing action-specific Tier 1 guards & Direct Move vs Staged Write gate per `domain_rules.md §4.2.1`, `§4.3`, `DEC-039`, `DEC-047`, `DEC-048`), and re-route resolved items strictly through **`Stage 2 → 3 → 4 → 5a → 6 (6a bursts → 6b global variants → 6c selection) → 7 → 8`** (with Stages `3` & `4` isolated strictly within selected `NeedsDateBatch` items per `DEC-053`, skipping `Step 6a` bursts for `manual_mtime`, skipping redundant Tier 2 re-analysis, and never running `Stage 5b` ahead of `Step 6a`) before `<ARCHIVE_ROOT>` (`DEC-023`, `DEC-041`).
- For approximate dates (`day_approx`, `month_approx`, `year_approx`), order items daytime-to-evening (deterministic M1.1 chain; + VLM `DEC-022` time-of-day buckets in M1.2, keyframe/`midday` for videos), assign unique monotonic counters/timestamps continuing past `folder_cursors` / `approx_bucket` (handling `23:59:59` overflow cleanly per `DEC-027` and `day_approx` tail saturation cleanly), write metadata losslessly per format/`exiftool`-fallback policy (`DEC-008`, `DEC-029`, `DEC-030`, `DEC-043`, `DEC-048`: localizing video timestamps via `DEC-021`, keeping `MediaCreateDate`/`TrackCreateDate` in UTC on self-contained videos while treating naive `.avi`/`.mpg`/`.mpeg` container/`RIFF` tags as local wall-clock time and persisting explicit-offset `.xmp`, never invoking `exiftool` on `RAW`/`.avi`/`.mpg`/`.mpeg` media itself), and store `date_precision` solely in Library Index (`DEC-026`).

### FR-7: Guardrails, Headless Core API, Agent Orchestration & Memory
- **M1.1 Deterministic Guardrails & Headless Core API:** Single-writer `.agent.lock`, mutual `<ARCHIVE_ROOT>`/`<STAGING_ROOT>` non-overlap validation, read-only `<ARCHIVE_ROOT>` protection, zero LLM/Agent delete tools (`unlink` limited strictly to deterministic post-move staging transitions and post-batch OS junk `.DS_Store`/AppleDouble `._*`/`Thumbs.db`/empty `_inbox/` subdir cleanup per `DEC-044`), non-overwriting moves (using `.__agent_<uuid>.partial` for cross-volume copy; strict abort on `FileExistsError` per `DEC-037`), mandatory all-or-nothing `DryRunPlan` (`plan_token`, `TTL = 24h`) + full `source_scope` snapshot staleness verification (all `_inbox/` excl. OS junk + `_needs_date/` targets for `_inbox/` runs; selected `NeedsDateBatch` + `Stages 5a`/`6b` `_needs_date/` items for `NeedsDateBatch` runs per `DEC-053`) + explicit user approval (`DEC-013`, `DEC-014`, `DEC-034`). In M1.2+ (`CR-002` / `DEC-055`), CLI uses `--library`/`--incoming` (aliases `--archive-root`/`--staging-root`), saved profile `~/.config/photo-library-agent/profile.json` (`setup` / `config show`), auto-managed OS app-data `data_dir`, and fails fast with `PolicyError` when unconfigured (no `sandbox/*` default).
- **M1.2 Agent/Executor & Two-Tier Memory:**
  1. *Library Index:* Persistent inventory of 100k+ archive items, `folder_cursors`, and crash-safe `staging_journal`.
  2. *Episodic / Preference Memory:* Supports inspecting, updating, and resetting numeric sensitivity thresholds via **CLI (`prefs show`, `prefs set <key> <value>`, `prefs reset [<key>|--all]`)** and **confirmation-gated Agent tools (`set_preference`, `reset_preference`)**, requiring explicit user confirmation before any Agent write/reset persists (`DEC-050`), constrained strictly within preliminary Guardrails `[min, max]` clamp bounds (`blur_laplacian_threshold` `[30.0, 250.0]`, `exposure_clip_ratio` `[0.70, 0.95]`, `variant_similarity_threshold` `[0.80, 0.96]`, `burst_similarity_threshold` `[0.82, 0.97]` on `64-bit perceptual_hash`—calibrated alongside exact metric formulas during M1.2 offline eval sandbox per `DEC-036`); **out-of-range writes fail fast with `PolicyError`** (plus defensive read clamping per `DEC-042`), and Memory is **strictly forbidden** from overriding quarantine rules or safety invariants (`DEC-003`, `DEC-004`, `DEC-005`, `DEC-014`, `DEC-032`, `DEC-037`).

---

## 5. Non-Functional Requirements (`DEC-028`, `DEC-036`)

- **NFR-1 — Scale & Performance (Apple Silicon SSD Benchmark):**
  - Initial read-only indexing of 100,000 `<ARCHIVE_ROOT>` objects completes in `<= 15 min` (`pixel_hash` on standard decoded images only; RAW skips Bayer demosaic, videos skip pixel decoding).
  - Incremental re-scan of unchanged files completes in `<= 30s`.
  - Peak process RSS memory stays `<= 1.5 GB` via bounded worker pools.
- **NFR-2 — Privacy:** 100% offline/local execution for media analysis and LLM/VLM inference (`DEC-001`).
- **NFR-3 — Safety, Atomicity & Offline Eval Accuracy:** Crash-safe staged write protocol (`PLANNED → PRE_HASH_SAVED → STAGED_METADATA_WRITTEN → ARCHIVED/QUARANTINED/NEEDS_DATE` with persisted `staged_tmp_path`/`staged_xmp_tmp_path`/`current_path`, `rollback_snapshot` recovery including `DEC-037` `FileExistsError` source-intact unlock, and Step 5 `unlink` *before* committing `QUARANTINED`), non-overwriting atomic moves (abort on `FileExistsError`), system volume I/O aborts without corrupting healthy files, unreferenced `.tmp_staging`/`*_exiftool_tmp`/`.__agent_<uuid>.partial` cleanup after reconciliation (never deleting non-agent user `*.partial` files per `DEC-044`), and `Dry-Run` snapshot staleness checks. Offline curated sandbox eval targets for M1.2:
  - Clutter/Screenshots: `Precision >= 95%`, `Recall >= 85%`
  - Low-Quality (`blur`/`exposure`/`bad_framing`): `Precision >= 90%`, `Recall >= 80%`
  - Global Variants: `Precision >= 95%`, `Recall >= 85%`
  *(Full `Batch Undo` with EXIF rollback is deferred per `DEC-015`.)*
- **NFR-4 — Modularity:** Strict separation between `UI (CLI/Headless Core API)`, `Agent/Executor`, `Guardrails/Permissions`, `Tools Facade`, and `Local LLM/VLM` provider.

---

## 6. Delivery Phases

Delivery follows Agile usable increments focused on eliminating manual ingestion first:

### Phase 1 — Automated Catalog Ingestion ("Stop Manual Updates")
- **Milestone 1.1 — Deterministic Ingestion Release (Replaces XnView + Safe Screenshot Guard + Core Guardrails):**
  - Read-only incremental index of `<ARCHIVE_ROOT>` (100k+ items, `pixel_hash` on standard images, `folder_cursors`) + Crash-Reconcile First.
  - Typed Headless Core API (`IndexStats`, `DryRunPlan`, `NeedsDateBatch`, `ExecutionResult`, `ProgressEvent`) + deterministic Guardrails + production-usable CLI pipeline on `_inbox/`: magic-bytes/hygiene/sidecar binding/corrupted/unsupported handling (`DEC-044`, `DEC-046`), `byte_exact`/`pixel_exact` deduplication (`_inbox/` ↔ `<ARCHIVE_ROOT>` & Stage 5a `_needs_date/`), safe OS-tag/mobile+desktop `.png` screenshot filtering + companion cascade (`DEC-024`, `DEC-033`), Live Photo `.mov` + same-folder same-stem paired `RAW` quarantine incl. undated still-photo inheritance (`DEC-035`, `DEC-045`), EXIF/`RIFF:DateTimeOriginal`/`XMP:DateCreated`/filename timestamp extraction (wall-clock `.avi` & video localization, `DEC-043`, `DEC-048`) + video TZ conversion + Two-Tier anomaly checks (`DEC-038`, `DEC-047`), `_needs_date/` CLI triage (`assign_date`/`approx`/`clock_shift`/`tz_retag`/`confirm_existing` + `--confirm-pre-1995`, `DEC-039`) + staged `exiftool`/`.xmp` write-back (`DEC-029`, `DEC-030`, `DEC-040`), precision-matched naming, and mandatory all-or-nothing `Dry-Run` approval (`DEC-034`, `DEC-037`).
  - *Accepted Trade-off (`DEC-017`):* Temporary lack of AI/VLM blur, bad-framing, variant, and burst filtering until M1.2.
- **Milestone 1.2 — Local AI Curation, Agent Loop & Preference Memory:**
  - Incremental `64-bit perceptual_hash` backfill on `<ARCHIVE_ROOT>` images (embedded previews for RAW).
  - Local VLM filtering on `<STAGING_ROOT>` before `<ARCHIVE_ROOT>`: active-batch burst best-shot selection (`_review/bursts/`), global perceptual/edited variants + cross-folder/`<ARCHIVE_ROOT>` `RAW+JPEG` matching (`_review/variants/`, `DEC-041`, `DEC-045`), blur/exposure/bad-framing incl. standalone `RAW` `bad_framing` + `>= 1024px` preview rule (`_review/low_quality/`, `DEC-049`), VLM-enhanced screenshots/camera-photographed screens (`photo_of_screen`)/receipts/memes + companion cascade (`_review/screenshots/`), and VLM `DEC-022` bucket ordering for approximate dates (plus keyframe/midday for `approx` videos).
  - Natural-language Agent/Executor loop, calibrated clamped Episodic Preference Memory (`prefs show/set/reset` CLI + confirmation-gated Agent tools with fail-fast `PolicyError`, `DEC-032`, `DEC-036`, `DEC-042`, `DEC-050`), `--use-mtime` `_needs_date/` resolution (`CR-001`), and end-user CLI UX (`--library`/`--incoming`, `setup`/`config show`, auto `data_dir`, global CLI install; `CR-002`, with standalone bundle deferred to Pre-Release).

### Phase 2 — Legacy Archive Audit & Enhancements
- Retrospective cleanup of historical 2008–present `<ARCHIVE_ROOT>` (including `< 1995` 8mm digitized film tagging `DEC-018`, resolving `pixel_exact` richer-EXIF archive copies and legacy `RAW`/Live `.mov` archive pairs `DEC-035`, optional GUI `Local Web UI`, full EXIF `Batch Undo` `DEC-015`, and two-way `_review/*` promotion `DEC-020`).

### Phase 3 — Local Search & Discovery
- Local semantic, event, and location search over the indexed archive as an independent complement or alternative to Google Photos (`DEC-012`).
