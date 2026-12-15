# Domain Rules & Canonical Conventions

This document defines the authoritative domain rules for the **Photo Library Organizer Agent**. Code and tests must treat these rules as the single source of truth.

---

## 1. Archive Directory Structure

All curated family photos and videos live under `<LIBRARY_ROOT>/<YYYY>/<MM Місяць>/<YYYY-MM-DD>/`.

- **`<YYYY>`**: 4-digit year (e.g., `2026`).
- **`<MM Місяць>`**: 2-digit zero-padded month + space + Ukrainian month name (Title Case):
  - `01 Січень`, `02 Лютий`, `03 Березень`, `04 Квітень`, `05 Травень`, `06 Червень`, `07 Липень`, `08 Серпень`, `09 Вересень`, `10 Жовтень`, `11 Листопад`, `12 Грудень`.
- **`<YYYY-MM-DD>`**: ISO date folder (e.g., `2026-12-01`).

**Example:**
`2026/12 Грудень/2026-12-01/2026-12-01 (19-02-11).jpg`

---

## 2. File Naming & Collision Rules

- **Canonical Filename:** `<YYYY-MM-DD> (<HH-MM-SS>).<ext>`
  - Uses 24-hour time (`HH`: `00`–`23`).
  - Extension `<ext>` is preserved in lowercase (e.g., `.jpg`, `.heic`, `.mov`, `.mp4`).
- **Same-Second Collision Rule:**
  - If two distinct non-duplicate files share the exact same `<YYYY-MM-DD> (<HH-MM-SS>)`, append a zero-padded sequence suffix:
    - First file: `2026-12-01 (19-02-11).jpg`
    - Second file: `2026-12-01 (19-02-11)_01.jpg`
    - Third file: `2026-12-01 (19-02-11)_02.jpg`
- **Photos & Videos Unified Rule:**
  - Videos (`.mov`, `.mp4`, `.avi`, `.m4v`, etc.) follow the **exact same** folder and filename rules as photos and are stored in the same `<YYYY-MM-DD>/` folder.

---

## 3. Global Quarantine & Review Folders

Review and triage folders live at `<LIBRARY_ROOT>` (not inside individual date folders) so that:
1. All items requiring human attention are centralized in one place.
2. External sync tools (e.g., Google Photos Backup & Sync) can watch `<YYYY>/` while excluding `_inbox/`, `_needs_date/`, and `_review/`.

| Folder | Purpose |
| :--- | :--- |
| `_inbox/` | Staging area for newly imported files awaiting organization |
| `_needs_date/` | Files missing reliable capture timestamps (8mm scans, stripped messenger files) |
| `_review/duplicates/` | Byte-exact, metadata-divergent, and non-selected burst frames |
| `_review/variants/` | Resized, social-media re-encoded, or edited versions of an archived original |
| `_review/low_quality/` | Blurry, severely over/underexposed, or badly framed photos |
| `_review/screenshots/` | Screenshots, receipts, documents, and memes |

---

## 4. Capture Timestamp Priority Hierarchy

When determining the capture date/time of a media file:
1. **EXIF / Container Capture Date:**
   - Photos: `EXIF:DateTimeOriginal` → `EXIF:CreateDate` → `XMP:DateCreated`.
   - Videos: `QuickTime:CreationDate` / `Keys:CreationDate` → `MediaCreateDate` / `TrackCreateDate` (converted to local timezone when UTC offset is present).
2. **Filename Pattern (Secondary / Validation):**
   - Recognize standard camera/phone/archive patterns (e.g., `2026-12-01 (19-02-11)`, `IMG_20261201_190211`, `PXL_20261201_190211000`, `VID_...`).
3. **No Reliable Timestamp:**
   - Do **not** blindly trust filesystem `mtime`/`ctime` (which is frequently reset during copy/transfer).
   - Route to `_needs_date/` with candidate hints (folder name, filesystem date, neighboring files) for user confirmation.

---

## 5. Duplicate Taxonomy

1. **Byte-Exact (`byte_exact`):** Identical cryptographic hash (SHA-256).
2. **Pixel-Exact / Metadata-Divergent (`pixel_exact`):** Identical decoded image pixels, differing metadata/container. Keep the file with richer, valid EXIF.
3. **Variant (`variant`):** Visually same scene, differing resolution, compression, crop, or filter/edit. Keep highest-resolution original; route variant to `_review/variants/`.
4. **Burst / Near-Duplicate (`burst`):** Distinct frames of the same moment captured within a short window. Recommend 1 best frame; route others to `_review/duplicates/`.
