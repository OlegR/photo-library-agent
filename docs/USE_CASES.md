# Use Cases & Acceptance Criteria

All scenarios follow **Given / When / Then** format and enforce the core safety invariant: **no file is modified without a `Dry-Run` plan, explicit approval, and a reversible transaction record.**

---

## UC-01: Multi-Source Batch Ingestion (`_inbox/` → `<ARCHIVE_ROOT>`)

**Actor:** User  
**Goal:** Replace manual XnView sorting/renaming and pre-sync cleanup when ingesting mixed dumps from family phones and external sources.

- **Given** `<STAGING_ROOT>/_inbox/` contains newly dumped `.heic`, `.jpg`, `.mov`, and `.mp4` files from multiple family phones and external shares, and `<ARCHIVE_ROOT>` is indexed read-only
- **When** the user asks the agent to organize `_inbox/`
- **Then** the agent runs all deduplication, quality/screenshot filtering, and date checks inside `<STAGING_ROOT>` **before** touching `<ARCHIVE_ROOT>`, and presents a `Dry-Run` plan showing:
  - Approved clean media mapped to `<ARCHIVE_ROOT>/<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>).<ext>` (photos and videos unified, collision suffixes applied)
  - Duplicates (against both `_inbox/` and the existing `<ARCHIVE_ROOT>` index) routed to `_review/duplicates/` or `_review/variants/`
  - Screenshots/clutter/low-quality shots routed to `_review/` so they never trigger Google Photos sync
  - Items missing reliable dates routed to `_needs_date/`
- **And** only after user approval does the agent execute the moves/renames and record a `batch_id` in the transaction log.

---

## UC-02: Byte-Exact & Metadata-Divergent Duplicate Handling

**Actor:** User  
**Goal:** Eliminate redundant copies without losing original metadata.

- **Given** two files have identical pixel content (or identical SHA-256)
  - Case A: Identical SHA-256 (`byte-exact`)
  - Case B: Identical decoded pixels, but one copy has corrupted/stripped EXIF (`metadata-divergent`)
- **When** the deduplication tool analyzes the pair
- **Then** the agent retains the copy with the most complete, uncorrupted metadata in the archive
- **And** proposes moving the redundant copy to `_review/duplicates/` in the `Dry-Run` plan.

---

## UC-03: Resized, Re-encoded, or Edited Variants

**Actor:** User  
**Goal:** Keep the highest-quality original while separating social-media/messenger compressions or creative edits for review.

- **Given** a 12 MP original photo and a 1080px messenger-compressed copy (or a color-graded/cropped edit of the same shot)
- **When** perceptual hashing / embedding similarity matches them above the variant threshold
- **Then** the agent keeps the highest-resolution original in `<YYYY>/<MM Місяць>/<YYYY-MM-DD>/`
- **And** proposes moving the compressed/edited copy to `_review/variants/` linked to the original in the UI, never auto-deleting it.

---

## UC-04: Burst Series & Best-Shot Selection

**Actor:** User  
**Goal:** Pick the single best photo from a rapid burst series and quarantine the rest.

- **Given** 6 consecutive photos of a family moment taken within 4 seconds
- **When** the agent groups the burst and runs local quality + VLM evaluation (sharpness, open eyes, framing)
- **Then** the agent marks 1 photo as `recommended_keeper` with a short rationale (e.g., *"sharpest focus, all eyes open"*)
- **And** proposes moving the other 5 to `_review/duplicates/` for side-by-side confirmation.

---

## UC-05: Low-Quality & Bad-Framing Filtering

**Actor:** User  
**Goal:** Keep blurry, severely over/underexposed, and badly framed shots out of the clean archive.

- **Given** a batch contains a motion-blurred photo, a pitch-black pocket shot, and a photo where a person's head is cut in half
- **When** the quality curation pipeline evaluates the batch
- **Then** the agent flags them with reason codes (`blur`, `exposure`, `bad_framing`)
- **And** proposes moving them to `_review/low_quality/`
- **And** respects user preference overrides (e.g., digitized 8mm film scans exempted from modern sharpness thresholds).

---

## UC-06: Screenshots, Receipts & Memes Separation

**Actor:** User  
**Goal:** Prevent non-memory utility images from polluting the family archive and Google Photos sync.

- **Given** `_inbox/` contains phone screenshots, payment receipts, and saved memes alongside family photos
- **When** the classifier inspects image dimensions, EXIF camera absence, and local VLM content tags
- **Then** the agent proposes moving utility images to `_review/screenshots/` instead of `<YYYY>/...`.

---

## UC-07: Missing & Approximate Date Correction (`_needs_date/`)

**Actor:** User  
**Goal:** Assign dates to media without reliable timestamps (external shares, legacy scans) and keep dozens/hundreds of approximate-date photos uniquely named and sorted from day to evening.

- **Given** a batch of files in `<STAGING_ROOT>/_needs_date/` has no reliable capture timestamp (e.g., 50 photos from *"July 2009"*, 1994 scans, or an event day without clock time)
- **When** the user supplies an approximate precision (`year`, `month`, or `day`)
- **Then** the agent orders the batch chronologically (morning/daytime → sunset/evening) using camera sequence cues and local VLM visual time-of-day analysis
- **And** assigns unique precision-matched identifiers (`<YYYY> (<NNNN>)`, `<YYYY-MM> (<NNNN>)`, or monotonic `<YYYY-MM-DD> (<HH-MM-SS>)` continuing past existing folder counters), records `date_precision` + `original_sha256` in the Library Index, losslessly writes matching monotonic anchor timestamps via `exiftool`, renames the files, and moves them into `<ARCHIVE_ROOT>` upon approval.

---

## UC-08: Batch Rollback (`Undo`)

**Actor:** User  
**Goal:** Safely revert any approved batch operation.

- **Given** a completed organization batch (`batch_id = B-20261215-01`)
- **When** the user triggers `Undo` for that batch
- **Then** the executor reverses all file moves/renames and EXIF metadata writes in reverse chronological order using the transaction log, restoring original paths, filenames, and prior metadata.

---

## UC-09: Bogus EXIF, Camera Clock Drift & Web Metadata Chaos

**Actor:** User  
**Goal:** Catch corrupted/epoch dates (`1970-01-01`), misconfigured photographer camera clocks, and chaotic web-event metadata before they enter `<ARCHIVE_ROOT>` and Google Photos.

- **Given** `_inbox/` contains 80 photos from a December 2026 event, plus 15 photos from a guest's camera whose EXIF says `1970-01-01` or `2019-03-14`, and 10 web-downloaded event photos with conflicting tags
- **When** the timestamp validator runs two-tier anomaly detection
- **Then** the `1970-01-01` files (hard anomaly) and the `2019-03-14` / conflicting-tag files (soft batch-outlier anomaly) are flagged and routed to `_needs_date/` instead of entering `<ARCHIVE_ROOT>`
- **And** for the guest camera's drifted clock, the user can apply a **Batch Time-Shift (`Δt`)** that preserves exact relative seconds between shots
- **And** upon approval, the agent writes corrected EXIF losslessly via `exiftool` while storing `original_sha256` and `original_exif_date` in the Library Index so future re-imports of the unedited source file are still recognized as duplicates.
