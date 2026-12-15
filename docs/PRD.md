# Product Requirements Document (PRD): Photo Library Organizer Agent

**Status:** Draft v0.1  
**Target Environment:** macOS (Apple Silicon), Local-First  
**Scale Target:** 100,000+ media objects (photos & videos, 2008–present)

---

## 1. Problem Statement & Vision

Managing a multi-decade personal photo and video library (~100,000 files across smartphones, legacy digital cameras, digitized 8mm film, and messenger exports) is error-prone and time-consuming:
1. **Metadata Fragility:** File creation/modification timestamps and EXIF tags are frequently lost or corrupted during copying, backups, and messenger transfers.
2. **Library Bloat & Clutter:** Exact duplicates, metadata-divergent copies, social-media re-encodes/edits, burst series, blurry/badly framed shots, and utility clutter (screenshots, receipts, memes) pollute the archive and inflate cloud sync (e.g., Google Photos).
3. **Hard-to-Assign Legacy Media:** Files without EXIF dates (e.g., digitized 8mm film, old scans) currently require tedious manual guesswork.

**Vision:** Build a **local-first, privacy-preserving AI Agent** that automates ingestion, deduplication, quality curation, and deterministic chronological organization of photos and videos—while keeping the user in full control via `Dry-Run` previews, explicit approvals, and reversible transactions.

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

- **Primary User:** Library owner managing a 100k+ item family archive on macOS, importing batches from phones/cameras into an inbox and periodically auditing legacy folders.
- **Interface Model:** **Headless Core + Thin UI**
  - **CLI:** High-throughput batch indexing, auditing, and scripted runs.
  - **Local Web UI (`localhost`):** Visual review of `Dry-Run` plans, side-by-side duplicate/burst comparison, `_needs_date/` triage, and one-click `Approve` / `Undo`.

---

## 4. Functional Requirements

### FR-1: Ingestion & Incremental Indexing
- Scan designated source directories (`_inbox/` or existing archive roots) incrementally.
- Support diverse legacy and modern formats: JPEG, HEIC/HEIF, PNG, RAW (CR2, NEF, ARW, DNG), TIFF, and videos (MOV, MP4, AVI, M4V, 3GP, MPG/MPEG).
- Persist file inventory, hashes, extracted metadata, and processing state in a local **Library Index** (SQLite/DuckDB) to avoid re-processing unchanged files across 100k+ items.

### FR-2: Date Extraction & Filename Standardization
- Resolve capture timestamp using a strict priority hierarchy (see [DOMAIN_RULES.md](DOMAIN_RULES.md)).
- Compute target path `<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>).<ext>` for both photos and videos.
- Handle timestamp collisions within the same second deterministically.
- Route files with no reliable capture date to the global `_needs_date/` queue.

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

### FR-6: Assisted No-EXIF Date Triage
- For items in `_needs_date/`, extract candidate hints from parent folder names, filenames, neighboring files, and optional local VLM visual context (season, apparent age/event).
- Allow the user to confirm or enter an approximate date/time, then apply standard renaming, folder placement, and optional EXIF write-back.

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

- **Phase 1 (MVP — Deterministic Core + Safety):** Incremental indexer, EXIF/video date extraction, collision-safe renaming, SHA-256 + perceptual duplicate detection, `Dry-Run` plan, transaction log + `Undo`, CLI.
- **Phase 2 (Local AI Curation & Agent):** Local VLM integration for burst best-shot selection, bad framing/blur/screenshot classification, `_needs_date/` assistant, Agent/Executor with Guardrails & Preference Memory, Local Web UI for visual review.
- **Phase 3 (Semantic Search & Discovery):** Local semantic/event/location search over the indexed archive as an independent complement to Google Photos.
