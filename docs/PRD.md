# Product Requirements Document (PRD): Photo Library Organizer Agent

**Status:** Draft v0.2  
**Target Environment:** macOS (Apple Silicon), Local-First  
**Scale Target:** 100,000+ existing archive items (2008–present) + ongoing multi-source imports

---

## 1. Problem Statement & Vision

Managing a multi-decade personal photo and video library (~100,000 files across family smartphones, external sources like friends/holidays/social media, legacy cameras, and digitized 8mm film) currently relies on a fragile, manual ingestion workflow:
1. **Manual Staging & Metadata Fixes:** Photos/videos from multiple family devices and external sources are dumped into one folder; external/social-media files often have stripped or wrong timestamps that must be fixed manually while the event date is still fresh in memory.
2. **Manual Tooling Steps:** Sorting into folders and batch renaming currently require multi-step manual runs in XnView (`Import and Sort` → `Batch Rename`), followed by manual inspection for duplicates and screenshots.
3. **Google Photos Sync Pollution:** Because the target `<ARCHIVE_ROOT>` auto-syncs to Google Photos immediately, any duplicates, screenshots, or bad shots imported into `<ARCHIVE_ROOT>` are uploaded to Google Photos before manual cleanup can remove them.
4. **Metadata Fragility:** File creation/modification timestamps and EXIF tags are frequently lost or corrupted during copying, backups, and messenger transfers.

**Vision:** Build a **local-first, privacy-preserving AI Agent** that completely replaces manual ingestion into the existing archive—handling pre-sync filtering, deduplication against the existing catalog, date correction, and deterministic chronological filing—while keeping the user in full control via `Dry-Run` previews, explicit approvals, and reversible transactions.

---

## 2. Goals & Non-Goals

### Goals
- **G1 — Reliable Chronological Archiving:** Organize photos and videos into the canonical `<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>).<ext>` structure so chronological order is preserved in filenames even if metadata is stripped later.
- **G2 — Nuanced Deduplication & Best-Shot Selection:** Detect byte-exact, pixel-exact (metadata-divergent), and resized/edited variant duplicates; group burst sequences and recommend the best frame.
- **G3 — Quality & Clutter Curation:** Flag technically degraded photos (blur, severe under/overexposure), poor framing (e.g., cut-off heads, accidental shots), and non-memory clutter (screenshots, receipts, memes) into global review queues.
- **G4 — Assisted Date Resolution for No-EXIF Media:** Surface files missing reliable capture dates in a dedicated `_needs_date/` workflow, using filename/folder heuristics and local VLM visual clues to suggest candidate dates for user confirmation.
- **G5 — Safe, Auditable Agent Execution:** Enforce strict `Dry-Run` planning, Human-in-the-Loop (HITL) approval for mutations, zero irreversible deletions, and full `Undo` via a transaction log.
- **G6 — Portfolio-Grade Engineering:** Clean layered architecture (`UI → Agent/Executor → Guardrails/Permissions → Tools Facade/Sandbox → Local LLM/VLM`), evaluation benchmarks, and living specifications.

### Non-Goals (Current Scope)
- **NG1 — Replacing Google Photos for Daily Browsing (MVP):** The user currently syncs the clean local `<YYYY>/` archive to Google Photos for viewing and search. Building a full Google Photos replacement UI is out of scope for MVP (planned as a Phase 3+ evolution over the local index).
- **NG2 — Cloud LLM Inference on Personal Photos:** Personal family media must not be sent to external cloud vision APIs; all AI inference runs locally.
- **NG3 — Irreversible File Deletion:** The agent must never permanently delete (`rm` / unlink) user media. Rejected or duplicate files are moved to global `_review/` folders.

---

## 3. Target User & Operating Model

- **Primary User:** Library owner managing an existing 100k+ item family archive on macOS, whose immediate priority is automating ongoing multi-source imports (`_inbox/` → `<ARCHIVE_ROOT>`) before tackling historical archive cleanup.
- **Sync Boundary:** `<ARCHIVE_ROOT>` (watched by Google Photos auto-sync) receives **only** curated, deduplicated, properly named media; `<STAGING_ROOT>` (`_inbox/`, `_needs_date/`, `_review/`) lives outside `<ARCHIVE_ROOT>` so unreviewed/quarantined files are never synced.
- **Interface Model:** **Headless Core + Thin UI**
  - **CLI:** High-throughput indexing, ingestion runs, and scripted workflows.
  - **Local Web UI (`localhost`):** Visual review of `Dry-Run` plans, side-by-side duplicate/burst comparison, `_needs_date/` triage, and one-click `Approve` / `Undo`.

---

## 4. Functional Requirements

### FR-1: Ingestion & Incremental Read-Only Archive Indexing
- Maintain a **read-only incremental index** of `<ARCHIVE_ROOT>` (100k+ existing files) in a local **Library Index** (SQLite/DuckDB)—storing file paths, SHA-256, perceptual hashes, and timestamps—so new imports are deduplicated and collision-checked against the existing catalog without modifying historical files.
- Scan `_inbox/` inside `<STAGING_ROOT>` for newly dumped batches across family devices and external sources.
- Support diverse legacy and modern formats: JPEG, HEIC/HEIF, PNG, RAW (CR2, NEF, ARW, DNG), TIFF, and videos (MOV, MP4, AVI, M4V, 3GP, MPG/MPEG).

### FR-2: Date Extraction, Anomaly Detection & Filename Standardization
- Resolve capture timestamp using the priority hierarchy and **two-tier anomaly detection** (hard epoch/invalid dates + soft batch-outlier/web-chaos checks; see [DOMAIN_RULES.md](DOMAIN_RULES.md)).
- Compute precision-matched target paths (`<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>).<ext>`, or `<YYYY>/<MM Місяць>/<YYYY-MM> (<NNNN>).<ext>`, or `<YYYY>/<YYYY> (<NNNN>).<ext>`) for both photos and videos.
- Handle timestamp collisions within the same second deterministically.
- Route files with missing or suspect capture dates to the global `_needs_date/` queue.

### FR-3: Multi-Tier Duplicate & Variant Detection
- **Byte-Exact Duplicates:** Identical SHA-256 hash.
- **Pixel-Exact / Metadata-Divergent Duplicates:** Identical visual content with different EXIF/container metadata (retain the copy with richer/uncorrupted metadata).
- **Resized / Re-encoded / Edited Variants:** Lower-resolution copies, social-media compressions, or filtered edits of an existing original (group together, keep original in archive, route variant to `_review/variants/`).

### FR-4: Burst Grouping & Best-Shot Selection
- Group near-duplicate burst/sequential shots taken within a short time window.
- Score candidates using deterministic metrics (sharpness, exposure) and local VLM assessment (open eyes, facial expression, framing).
- Recommend one primary keeper and route alternatives to `_review/duplicates/` (or `_review/bursts/`) for user confirmation.

### FR-5: Low-Quality & Non-Archive Clutter Filtering
- Detect blurry, severely underexposed/overexposed, and poorly framed images (e.g., cut-off heads, accidental pocket/floor shots) → `_review/low_quality/`.
- Classify screenshots, receipts, documents, and memes → `_review/screenshots/`.

### FR-6: Assisted Date Correction, Lossless EXIF Write-Back & Approximate Ordering (`_needs_date/`)
- For items in `_needs_date/` (missing dates, bogus `1970`/epoch dates, camera clock drift, or web/event metadata chaos), extract candidate hints from parent folder names, filenames, neighboring batch timestamps, and local VLM visual context.
- Support **Batch Time-Shift (`Δt`)** for correcting misconfigured camera clocks/timezones while preserving relative frame intervals.
- For **approximate dates** shared across many files (e.g., year `1994`, month `2009/07 Липень`, or a day without clock time), order items chronologically from daytime to evening using sequence numbers and local VLM time-of-day cues, then assign unique monotonic `(HH-MM-SS)` timestamps or zero-padded counters `(NNNN)` with mirrored anchor EXIF timestamps.
- **Losslessly write the confirmed timestamp back to file metadata via `exiftool`** (without pixel re-encoding) so Google Photos sorts accurately, while preserving `original_sha256`, `original_exif_date`, `pixel_hash`, and `date_precision` in the **Library Index** for future deduplication.

### FR-7: Agent Orchestration, Memory & Guardrails
- Natural-language task execution (e.g., *"Process new phone photos from `_inbox/`, keep edited variants for my review, and show me a dry-run plan"*).
- **Two-Tier Memory:**
  1. *Library Index:* Structured state of all 100k+ files, hashes, clusters, and transaction history.
  2. *Episodic / Preference Memory:* User rules and overrides (e.g., *"never flag 8mm scans as blurry"*, *"always keep both RAW and edited JPEG"*).
- **Guardrails & Policy Layer:** Path allowlists (sandboxed to configured library roots), mandatory `Dry-Run` plan generation before any file move/rename, and atomic transaction logging for `Undo`.

---

## 5. Non-Functional Requirements

- **NFR-1 — Scale & Performance:** Must index and deduplicate 100,000+ objects without loading full-resolution media into VLM context. Deterministic hashing/EXIF/perceptual-hash stages filter candidates before invoking local VLM.
- **NFR-2 — Privacy:** 100% offline/local execution for media analysis and LLM/VLM inference.
- **NFR-3 — Safety & Recoverability:** Every file mutation (move, rename, EXIF update) is logged with `(source_path, target_path, operation, batch_id, timestamp)` and supports batch rollback (`Undo`).
- **NFR-4 — Modularity:** Strict separation between `UI`, `Agent/Executor`, `Guardrails/Permissions`, `Tools Facade`, and `Local LLM/VLM` provider so models or UIs can be swapped independently.

---

## 6. Delivery Phases

Delivery is strictly sequenced so the user stops manual daily ingestion first, before expanding to legacy cleanup or search:

### Phase 1 — Automated Catalog Ingestion ("Stop Manual Updates")
**Goal:** Replace manual XnView sorting/renaming, pre-sync duplicate/clutter checks, and manual date correction for all new incoming batches, ensuring only clean media enters `<ARCHIVE_ROOT>` (and Google Photos). Existing `<ARCHIVE_ROOT>` files are indexed **read-only** and never mutated.

- **Milestone 1.1 — Deterministic Ingestion Core & Safety (Replaces XnView Import + Rename):**
  - Read-only incremental indexer for the existing 100k+ `<ARCHIVE_ROOT>` (paths, SHA-256, perceptual hashes, timestamps).
  - Pre-archive ingestion pipeline on `_inbox/`: EXIF/video timestamp resolution, collision-safe `<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>).<ext>` naming, byte-exact & pixel-exact deduplication (within `_inbox/` and against `<ARCHIVE_ROOT>`), `_needs_date/` triage with EXIF write-back, `Dry-Run` plan, transaction log + `Undo`, CLI.
- **Milestone 1.2 — Pre-Sync AI Curation, Agent Loop & Visual Review:**
  - Local VLM filtering on `<STAGING_ROOT>` *before* files enter `<ARCHIVE_ROOT>`: screenshots/receipts/memes (`_review/screenshots/`), blurry/exposed/badly framed shots (`_review/low_quality/`), burst best-shot selection (`_review/duplicates/`), and resized/social-media variants (`_review/variants/`).
  - Agent/Executor with Guardrails/Permissions and Episodic Preference Memory, plus a Local Web UI for side-by-side visual review and one-click approval before moving files into `<ARCHIVE_ROOT>`.

### Phase 2 — Legacy Archive Audit & Cleanup (Existing 2008–Present Library)
**Goal:** Apply the proven deduplication, quality curation, and assisted `_needs_date/` workflows (including digitized 8mm film) retrospectively across the existing 100,000+ item `<ARCHIVE_ROOT>`.

### Phase 3 — Local Search & Discovery
**Goal:** Provide local semantic, event, and location search over the indexed archive as an independent complement or alternative to Google Photos.
