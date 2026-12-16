# Domain Rules & Canonical Conventions

This document defines the authoritative domain rules for the **Photo Library Organizer Agent**. Code and tests must treat these rules as the single source of truth.

---

## 1. Archive & Staging Directory Separation

To protect cloud sync (Google Photos), the workspace strictly separates the **clean synced archive** from the **unsynced staging workspace**:

- **`<ARCHIVE_ROOT>` (Synced to Google Photos):** Contains **only** curated, deduplicated, properly named year folders:
  `<ARCHIVE_ROOT>/<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>).<ext>`
- **`<STAGING_ROOT>` (Excluded from Google Photos Sync):** Lives outside `<ARCHIVE_ROOT>` (e.g., sibling folder) and holds `_inbox/`, `_needs_date/`, and `_review/` so raw dumps, duplicates, screenshots, and un-dated items are never uploaded to Google Photos.

**Pre-Sync Ordering Invariant:** All timestamp resolution, deduplication, quality filtering, and user approval happen inside `<STAGING_ROOT>` **before** approved files are moved into `<ARCHIVE_ROOT>`.

### Canonical Archive Folder Format (Precision-Matched Depth)

Folder depth strictly matches the known date precision—**no** ad-hoc season or text folders (e.g., never create `"2009 Літо"`):

| Known Precision | Folder Path | Example |
| :--- | :--- | :--- |
| **Day known** (`exact`, `shifted_clock`, `day_approx`) | `<ARCHIVE_ROOT>/<YYYY>/<MM Місяць>/<YYYY-MM-DD>/` | `2026/12 Грудень/2026-12-01/` |
| **Month known only** (`month_approx`) | `<ARCHIVE_ROOT>/<YYYY>/<MM Місяць>/` | `2009/07 Липень/` |
| **Year known only** (`year_approx`) | `<ARCHIVE_ROOT>/<YYYY>/` | `1994/` |

- **`<YYYY>`**: 4-digit year (e.g., `2026`).
- **`<MM Місяць>`**: 2-digit zero-padded month + space + Ukrainian month name (Title Case):
  - `01 Січень`, `02 Лютий`, `03 Березень`, `04 Квітень`, `05 Травень`, `06 Червень`, `07 Липень`, `08 Серпень`, `09 Вересень`, `10 Жовтень`, `11 Листопад`, `12 Грудень`.
- **`<YYYY-MM-DD>`**: ISO date folder (e.g., `2026-12-01`).

**Example:**
`<ARCHIVE_ROOT>/2026/12 Грудень/2026-12-01/2026-12-01 (19-02-11).jpg`

---

## 2. File Naming & Collision Rules (Precision-Matched)

Extension `<ext>` is always preserved in lowercase (e.g., `.jpg`, `.heic`, `.mov`, `.mp4`), and 24-hour time (`HH`: `00`–`23`) is used when timestamps are present:

| Known Precision | Target Filename | Example |
| :--- | :--- | :--- |
| **Day + Time known** (`exact`, `shifted_clock`) | `<YYYY-MM-DD> (<HH-MM-SS>).<ext>` | `2026-12-01 (19-02-11).jpg` |
| **Day known, time unknown** (`day_approx`) | `<YYYY-MM-DD> (<HH-MM-SS>).<ext>` *(synthetic monotonic time ordered day → evening)* | `2026-12-01 (13-00-01).jpg` |
| **Month known only** (`month_approx`) | `<YYYY-MM> (<NNNN>).<ext>` *(zero-padded chronological counter)* | `2009-07 (0001).jpg` |
| **Year known only** (`year_approx`) | `<YYYY> (<NNNN>).<ext>` *(zero-padded chronological counter)* | `1994 (0001).jpg` |

- **Same-Second Collision Rule:**
  - If two distinct non-duplicate files share the exact same `<YYYY-MM-DD> (<HH-MM-SS>)`, append a zero-padded sequence suffix:
    - First file: `2026-12-01 (19-02-11).jpg`
    - Second file: `2026-12-01 (19-02-11)_01.jpg`
    - Third file: `2026-12-01 (19-02-11)_02.jpg`
- **Counter Continuity Rule (`month_approx` / `year_approx`):**
  - Before assigning `<NNNN>`, inspect existing files in the target folder (via the **Library Index**) and start at `max_existing_counter + 1` so new batches never collide with earlier imports.
- **Photos & Videos Unified Rule:**
  - Videos (`.mov`, `.mp4`, `.avi`, `.m4v`, etc.) follow the **exact same** precision-matched folder and filename rules as photos and are stored in the same target folder.

---

## 3. Global Quarantine & Review Folders (`<STAGING_ROOT>`)

Review and triage folders live at `<STAGING_ROOT>` (outside `<ARCHIVE_ROOT>` and never inside individual date folders) so that:
1. All items requiring human attention are centralized in one place.
2. Google Photos Backup & Sync watches `<ARCHIVE_ROOT>` only and never syncs raw imports, duplicates, or screenshots.

| Folder | Purpose |
| :--- | :--- |
| `<STAGING_ROOT>/_inbox/` | Staging area for multi-device / external media dumps awaiting processing |
| `<STAGING_ROOT>/_needs_date/` | Files missing reliable capture timestamps OR flagged with hard/soft date anomalies (e.g., `1970`, camera clock drift, web chaos, 8mm scans) |
| `<STAGING_ROOT>/_review/duplicates/` | Byte-exact, metadata-divergent, and non-selected burst frames |
| `<STAGING_ROOT>/_review/variants/` | Resized, social-media re-encoded, or edited versions of an archived original |
| `<STAGING_ROOT>/_review/low_quality/` | Blurry, severely over/underexposed, or badly framed photos |
| `<STAGING_ROOT>/_review/screenshots/` | Screenshots, receipts, documents, and memes |

---

## 4. Capture Timestamp Resolution, Anomaly Detection & Write-Back

### 4.1 Extraction Priority
When determining the capture date/time of a media file:
1. **EXIF / Container Capture Date:**
   - Photos: `EXIF:DateTimeOriginal` → `EXIF:CreateDate` → `XMP:DateCreated`.
   - Videos: `QuickTime:CreationDate` / `Keys:CreationDate` → `MediaCreateDate` / `TrackCreateDate` (converted to local timezone when UTC offset is present).
2. **Filename Pattern (Secondary / Validation):**
   - Recognize standard camera/phone/archive patterns (e.g., `2026-12-01 (19-02-11)`, `IMG_20261201_190211`, `PXL_20261201_190211000`, `VID_...`).
3. **Untrusted Filesystem Dates:**
   - Never blindly trust filesystem `mtime`/`ctime` (frequently reset during copying/transfers).

### 4.2 Two-Tier Timestamp Anomaly Detection
Existing EXIF tags are **not** trusted unconditionally. Every file passes two validation tiers before entering `<ARCHIVE_ROOT>`:
- **Tier 1 — Hard Anomalies (Auto-route to `_needs_date/`):**
  - Null/zeroed timestamps (`0000:00:00 00:00:00`).
  - Known epoch/factory-reset dates (`1970-01-01`, `1904-01-01`, `1980-01-01`, `2000-01-01`).
  - Future dates (`> current_timestamp + 24h`) or pre-digital dates (`< 1995-01-01`, unless explicitly tagged as an analog/8mm scan).
- **Tier 2 — Soft / Contextual Anomalies (Flag `suspect_date` for user confirmation):**
  - *Batch Outliers:* Files from a specific camera/device whose timestamps diverge sharply from the rest of the same import/event batch (e.g., wrong year or timezone offset due to unset camera clock).
  - *Metadata Chaos / Tag Conflict:* Severe mismatch between `DateTimeOriginal`, `CreateDate`, and filename timestamp, or web/social-media export signatures (`Make`/`Model` stripped) with inconsistent timestamps.

### 4.3 Lossless EXIF Write-Back, Provenance & Batch Time-Shift
Because Google Photos sorts media by internal EXIF/QuickTime metadata rather than filenames:
- **Lossless Write-Back:** When the user confirms or assigns a corrected timestamp, the agent writes the resolved timestamp losslessly into file metadata via `exiftool` (no pixel re-encoding) alongside setting the canonical filename.
- **Provenance Preservation:** Before modifying metadata, the **Library Index** records `original_sha256`, `original_exif_date`, `pixel_hash`, and `date_precision` (`exact`, `shifted_clock`, `day_approx`, `month_approx`, `year_approx`). This ensures future re-imports of the unmodified source file are still caught as duplicates.
- **Batch Time-Shift (`Δt`):** For camera clock drift or wrong timezones across a group of shots, the user can apply a relative offset `Δt` (e.g., `+5 years` or `+2 hours`), preserving exact relative seconds between frames.

### 4.4 Approximate Dates & Chronological Synthesis
When dozens or hundreds of files share an approximate date (e.g., July 2009, year 1994, or an event day without clock time):
- **Unique Monotonic Identifiers & Mirrored EXIF:**
  - First, order all items in the group chronologically (see below).
  - For `day_approx`: assign unique monotonically increasing synthetic `(<HH-MM-SS>)` timestamps and mirror them in EXIF via `exiftool`.
  - For `month_approx` / `year_approx`: assign zero-padded chronological counters `(<NNNN>)` starting after any existing files in that target folder, and write valid anchor EXIF dates (`YYYY:MM:01` or `YYYY:01:01`) with matching monotonically increasing synthetic times (`09:00:01`, `09:00:02`, ...) via `exiftool` so Google Photos sorts in the exact same order.
- **Time-of-Day & Sequence Ordering:** Ordering within an approximate batch combines:
  1. Preserved relative cues (camera sequence numbers like `IMG_0012` → `IMG_0013`, or relative time deltas when only the date was wrong).
  2. Visual content analysis (local VLM estimating time of day—morning, midday, golden hour/sunset, evening, night—and scene progression) so morning/daytime shots sort before evening shots.
  3. Optional manual reorder in the review UI before final commit to `<ARCHIVE_ROOT>`.

---

## 5. Duplicate Taxonomy

1. **Byte-Exact (`byte_exact`):** Identical cryptographic hash (SHA-256).
2. **Pixel-Exact / Metadata-Divergent (`pixel_exact`):** Identical decoded image pixels, differing metadata/container. Keep the file with richer, valid EXIF.
3. **Variant (`variant`):** Visually same scene, differing resolution, compression, crop, or filter/edit. Keep highest-resolution original; route variant to `_review/variants/`.
4. **Burst / Near-Duplicate (`burst`):** Distinct frames of the same moment captured within a short window. Recommend 1 best frame; route others to `_review/duplicates/`.
