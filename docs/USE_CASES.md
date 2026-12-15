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

## UC-07: External & No-EXIF Media Date Correction (`_needs_date/`)

**Actor:** User  
**Goal:** Assign capture dates to photos/videos from external sources (friends, holidays, social media) or legacy scans without reliable EXIF before archiving.

- **Given** a file has no reliable EXIF or container capture date (e.g., an image received via messenger from a friend's party, or `scan_042.avi` from 8mm film)
- **When** the agent processes the file
- **Then** it routes the file to `<STAGING_ROOT>/_needs_date/` instead of guessing silently or placing it in `<ARCHIVE_ROOT>`
- **And** surfaces any available clues (folder name, file mtime, neighboring batch timestamps, or VLM visual cues)
- **And** once the user supplies/confirms the approximate date/time, the agent writes the timestamp back to file metadata (where format-supported), renames the file, and moves it into `<ARCHIVE_ROOT>/<YYYY>/<MM Місяць>/<YYYY-MM-DD>/`.

---

## UC-08: Batch Rollback (`Undo`)

**Actor:** User  
**Goal:** Safely revert any approved batch operation.

- **Given** a completed organization batch (`batch_id = B-20261215-01`)
- **When** the user triggers `Undo` for that batch
- **Then** the executor reverses all file moves/renames in reverse chronological order using the transaction log, restoring original paths and filenames.
