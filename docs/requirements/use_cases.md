# Use Cases & Acceptance Criteria

All active scenarios follow **Given / When / Then** format and enforce core Phase 1 safety invariants: **mandatory all-or-nothing `Dry-Run` + explicit approval (`DEC-014`, `DEC-034`), non-overwriting moves (`DEC-003`, `DEC-037`), strictly read-only existing `<ARCHIVE_ROOT>` (`DEC-004`), and zero irreversible media deletions (`DEC-003`).**

---

## UC-01: Multi-Source Batch Ingestion (`_inbox/` → `<ARCHIVE_ROOT>`)
**Phase:** `Phase 1 / M1.1` (VLM filters added in `M1.2`)  
**Goal:** Replace manual XnView sorting/renaming when ingesting mixed dumps from family phones and external sources without polluting Google Photos sync.

- **Given** `<ARCHIVE_ROOT>` already contains `2026/12 Грудень/2026-12-01/2026-12-01 (19-02-11).jpg`, and `<STAGING_ROOT>/_inbox/` contains new `.heic`, `.jpg`, `.mov`, and `.mp4` files (including a distinct phone photo at `2026-12-01 (19-02-11).jpg`, a matching `.mp4` at that same second, a Live Photo `.mov`, a same-folder `RAW+JPEG` pair, `.jpg` with an incoming `.xmp` containing `XMP:Rating = 5`, `.webp`/`.gif`/`.mts`/`.aae` excluded files, a `.webp` payload disguised as `meme.jpg`, a genuine PNG payload saved with mismatched extension `banner.jpg`, two 0-byte `IMG_0001.jpg` files in separate subfolders, a user `backup.partial` file, and OS junk `.DS_Store`, `._IMG_0001.jpg`, `Thumbs.db`)
- **When** the user runs ingestion on `_inbox/`
- **Then** Stages 1–7 acquire `.agent.lock`, execute **strictly read-only** inside `<STAGING_ROOT>`, release `.agent.lock` while awaiting confirmation, and emit `DryRunPlan` (`plan_token`, `ProgressEvent`) showing:
  - Both 0-byte files queued for `_review/corrupted/` (`IMG_0001__e3b0c4.jpg`, `IMG_0001__e3b0c4_01.jpg`; any image failing Stage 2/3/5b/6/7 decoding likewise routes + bound `.xmp` to `_review/corrupted/`)
  - Disguised `meme.jpg` (`.webp` magic bytes), extension-mismatched `banner.jpg` (PNG payload saved as `.jpg`, routed + any bound `.xmp` without hidden renaming per `DEC-046`), `.webp`, `.gif`, `.mts`, `backup.partial`, Apple `.aae`, and the `.xmp` accompanying `.jpg` (`DEC-029`, `DEC-031`, `DEC-040` — preserving original name in `_review/unsupported/` without mutating the `exact` `.jpg` to import `XMP:Rating`) queued for `_review/unsupported/`
  - Live Photo `.mov` and same-folder paired `RAW` queued for `_review/variants/` (`DEC-016`, `DEC-045`)
  - `_01` suffix applied to the incoming `2026-12-01 (19-02-11).jpg` colliding with existing `<ARCHIVE_ROOT>` (`2026-12-01 (19-02-11)_01.jpg`), leaving distinct `.mp4` without `_01`
  - Approved clean photos & videos mapped to unified `<ARCHIVE_ROOT>/<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>).<ext>` paths
- **And** after explicit **all-or-nothing** approval (`DEC-034`), Stage 8 re-acquires `.agent.lock`, writes `PRE_HASH_SAVED` (with `current_path`) for every item, executes non-overwriting atomic moves (`<ARCHIVE_ROOT>`, `_review/*`, `_needs_date/`), inserts archived rows into `archive_items` + increments `index_version`, unlinks leftover `.DS_Store`/`._*`/`Thumbs.db` + empty `_inbox/` subfolders without touching user `*.partial` (`DEC-044`), and returns `ExecutionResult`.

---

## UC-02: Byte-Exact & Pixel-Exact Duplicate Handling (`_inbox/` ↔ `_needs_date/` ↔ `<ARCHIVE_ROOT>`)
**Phase:** `Phase 1 / M1.1`  
**Goal:** Eliminate redundant copies across archive, pending triage, and inbox while keeping `<ARCHIVE_ROOT>` strictly read-only and respecting timestamp availability.

- **Given** an incoming `_inbox/` file matches an item in `<ARCHIVE_ROOT>`, `_needs_date/`, or `_inbox/`:
  - Case A: Identical SHA-256 or matching `original_sha256`/`post_edit_sha256` (`byte_exact`) — including an incoming `RAW` matching an already-archived `RAW`
  - Case B: Identical orientation-normalized decoded pixels (`pixel_exact`), differing EXIF completeness score (`0–5` across `DateTimeOriginal`, `Make`, `Model`, combined `GPS`, `LensModel`)
  - Case C: Matches an existing item in `_needs_date/` (either `undated` or Tier 2 `suspect_date`)
- **When** Stage 2 (`_inbox/` vs `<ARCHIVE_ROOT>` & `_inbox/`) runs before Stage 4 companions (`duplicates > variants`), and Stage 5a (`_inbox/` ↔ `_needs_date/`) runs immediately after Stage 5 timestamp validation
- **Then** if matched against `<ARCHIVE_ROOT>`, `<ARCHIVE_ROOT>` stays untouched (`DEC-004`) and the incoming duplicate (+ bound `.xmp`) queues for `_review/duplicates/` (flagged `richer_exif_for_phase2 = true` if incoming score is higher)
- **And** at Stage 5a (`DEC-034`), if incoming `_inbox/` has a valid non-anomalous `resolved_timestamp`, it wins and marks the `_needs_date/` duplicate (`undated` or `suspect_date`) for `_review/duplicates/` (protected in `DryRunPlan.source_scope`); if incoming is also Tier 1/2, existing `_needs_date/` stays and incoming routes to `_review/duplicates/`
- **And** within `_inbox/`, the copy with the highest EXIF completeness score proceeds and the duplicate moves to `_review/duplicates/`.

---

## UC-03: Global Variants & Companion Extraction (`ProRAW`, `.xmp` Precedence & Reverse Pairs)
**Phase:** `Phase 1 / M1.1` (companions) & `M1.2` (global perceptual variants)  
**Goal:** Quarantine companion `RAW`/Live Photo `.mov`, protect against false stem collisions, handle `.xmp` collisions/precedence and reverse archive pairs cleanly, and catch social-media variants regardless of date.

- **Given** `_inbox/` contains:
  - (a) `DSC_0010.nef + DSC_0010.jpg + DSC_0010.xmp`, `DSC_0011.nef + DSC_0011.nef.xmp + DSC_0011.xmp` on the same file, `mixed_01.jpg + mixed_01.png + mixed_01.xmp` (ambiguous non-RAW `<stem>.xmp`), `0-byte clip_09.avi + valid clip_09.mp4 + clip_09.xmp`, `a/DSC_001.nef + a/DSC_001.xmp` + `b/DSC_001.jpg + b/DSC_001.xmp` (distinct media extensions sharing `<stem>.xmp` in flat staging), plus two subfolders `c/DSC_002.nef + c/DSC_002.xmp` and `d/DSC_002.nef + d/DSC_002.xmp` matching paired `.jpg`s (testing staging `.xmp` collision inheritance)
  - (b) Apple ProRAW `IMG_100.dng + IMG_100.heic`, plus `IMG_200.jpg + IMG_200.mov` (Live Photo `ContentIdentifier`) `+ IMG_200.xmp` (no RAW)
  - (c) Flat `_inbox/` containing Canon `IMG_0001.cr2` (2018) and iPhone `IMG_0001.jpg` (2026) with conflicting `Make`/`Model` and `> 1s` dates; `DSC_0050.nef` (valid EXIF) + undated `DSC_0050.jpg` (`missing_date`/`zero_date`, matching `Make`/`Model`/aspect ratio); `DSC_0051.nef` (`1970-01-01` Tier 1 date) + undated `DSC_0051.jpg`; plus a 0-byte corrupted `IMG_0002.jpg` alongside a valid `IMG_0002.cr2`
  - (d) In **M1.1 vs M1.2** (`DEC-045`): an incoming `RAW` whose `.jpg` lives in `<ARCHIVE_ROOT>` (or a different `_inbox/` subfolder), AND an incoming `.heic` whose `RAW`/Live `.mov` already sits in `<ARCHIVE_ROOT>`
  - (e) An undated 1080px messenger compression matching a 12 MP original in `<ARCHIVE_ROOT>`, two undated resized copies of the same photo inside `_inbox/` (Tier 1/2 ↔ Tier 1/2), plus a standalone `RAW` matching an equal-area `JPEG`
- **When** Stage 4 companion extraction and Stage 5b/6 global perceptual variant matching run
- **Then**:
  - `DSC_0010.xmp` binds to `DSC_0010.nef`, `DSC_0011.nef.xmp` takes precedence over `DSC_0011.xmp` (`DSC_0011.xmp` and ambiguous non-RAW `mixed_01.xmp` route to `_review/unsupported/`), `clip_09.xmp` binds cleanly to valid `clip_09.mp4` once `0-byte clip_09.avi` isolates in Stage 1, `a/b` distinct-extension `.xmp` files normalize to `DSC_001.nef.xmp` and `DSC_001.jpg.xmp` without collision (`AUD-008`), `c/d` collision moves inherit parent stems (`DSC_002.nef.xmp` and `DSC_002__<parent_sha6>.nef.xmp` in `_review/variants/`), `IMG_200.mov` goes to `_review/variants/`, and `IMG_200.xmp` binds to `IMG_200.jpg` (moving to `_review/unsupported/` on archival per `DEC-029`, `DEC-040`)
  - Canon `IMG_0001.cr2` and valid `IMG_0002.cr2` (whose 0-byte `.jpg` went to `_review/corrupted/` in Stage 1) are **not** falsely quarantined as `paired_raw`; undated `DSC_0050.jpg` inherits the valid capture date from paired `DSC_0050.nef` (`date_source = inherited_raw`, written via Stage 8 Step 3 Staged Write) while `DSC_0050.nef` routes to `_review/variants/` (`DEC-045`), whereas `DSC_0051.jpg` does **not** inherit `1970-01-01` Tier 1 date from `DSC_0051.nef`!
  - In **M1.1**, cross-folder and `<ARCHIVE_ROOT>` `RAW+JPEG` matching stay inactive (same-folder + same-stem only per `DEC-045`); in **M1.2**, an incoming `RAW` matching `<ARCHIVE_ROOT>` `.jpg` via `Make/Model`, `<= 1s` DTO, `1%` aspect ratio, and embedded-preview `64-bit perceptual_hash >= 0.90` routes to `_review/variants/`, while the incoming `.heic` paired with an older archive `RAW`/Live `.mov` is explicitly exempt in `Step 6b` (`DEC-035`, `DEC-051`) and archives normally into `<ARCHIVE_ROOT>` (`UC-03(d)` preserved!)
  - The undated 1080px compression routes directly to `_review/variants/`, the two Tier 1/2 `_inbox/` copies deduplicate in Stage 5b sending only the higher-res copy to `_needs_date/`, and between standalone `RAW` and equal-area `JPEG`, `JPEG` wins (`(HEIC == PNG == TIFF) > JPEG > RAW`, `DEC-041`).

---

## UC-04: Batch Burst Series & Best-Shot Selection
**Phase:** `Phase 1 / M1.2`  
**Goal:** Pick the single best photo from a rapid active-batch burst series (including across midnight and partial archive matches) without `0.90` variants swallowing `0.92` bursts, and quarantine alternatives into `_review/bursts/`.

- **Given** an active batch contains 6 consecutive exact-clock photos (`exact`, `filename_parsed`, or `shifted_clock`—never synthetic `approx` items; including standalone `RAW` and same-second shots carrying `SubSecTimeOriginal`) from the same `(Make, Model)` (or `"unknown_device"` + normalized `long_edge x short_edge`) taken within `<= 5 seconds` across `23:59:58`..`00:00:02` with pairwise consecutive `64-bit perceptual_hash` similarity `>= 0.92` (plus an older shot in `<ARCHIVE_ROOT>` with similarity `0.81 < 0.90`, AND an outside-burst 2 MP messenger variant arriving 2 hours later matching burst frame #1), AND a second scenario where 2 frames of a 6-frame burst match existing `<ARCHIVE_ROOT>` items at `>= 0.90` (and a 2-frame burst has 1 frame matching `<ARCHIVE_ROOT>`)
- **When** Stage 6 runs Step 6a (intra-batch burst clustering sorted by `(normalized_capture_ts, SubSecTimeOriginal_or_0, natural_filename)`) before Step 6b (symmetric global variants across `<ARCHIVE_ROOT>`, `remaining _needs_date/`, and all active batch items excluding intra-burst pairs) and Step 6c (VLM + sharpness + `exposure balance` = `min(max(dark_ratio, bright_ratio))` selection, with deterministic fallback `sharpness → exposure balance → EXIF score → size → filename`)
- **Then** intra-batch `Global Variants` (`0.90`) does **not** swallow the burst (`DEC-041`), Step 6b catches the 2 MP outside-burst variant against burst frame #1 into `_review/variants/` without harming the burst, the `0.81` archive shot does not trigger `bursts` or `variants`, 1 photo is marked `recommended_keeper` for `<ARCHIVE_ROOT>`, and the other 5 route to `_review/bursts/` in `DryRunPlan`
- **And** in the partial archive-match scenario (`DEC-041` amended), Step 6b routes **ONLY** the matched frame(s) to `_review/variants/`, leaving the 4 unmatched frames of the 6-frame burst for Step 6c (1 `recommended_keeper` + 3 `_review/bursts/`), while the 1 surviving unmatched frame of the 2-frame burst proceeds directly to Stage 7 / archival without `_review/bursts/`.

---

## UC-05: Low-Quality & Bad-Framing Filtering
**Phase:** `Phase 1 / M1.2`  
**Goal:** Keep blurry, severely over/underexposed, and badly framed shots out of `<ARCHIVE_ROOT>`.

- **Given** an `_inbox/` batch contains a motion-blurred photo, a pitch-black pocket shot, a photo where a person's head is cut in half, a standalone `RAW` with an underexposed `640px` embedded preview, a healthy standalone `RAW` with **no** embedded JPEG preview (`absent`), and a standalone `RAW` with a `1600px` blurry/badly-framed preview (plus a `RAW` with a corrupted undecodable preview)
- **When** Stage 7 evaluates the batch
- **Then** the blurry/dark/badly-framed `.jpg`s and the `1600px` standalone `RAW` (`DEC-049`) flag with reason codes (`blur`, `exposure`, `bad_framing`) and route to `_review/low_quality/`, the `640px` standalone `RAW` skips deterministic `blur`/`exposure` (evaluated only for `bad_framing`) and archives cleanly, the healthy standalone `RAW` with *absent* preview skips Stage 7 (`perceptual_hash = NULL`) without landing in `_review/corrupted/`, and only the undecodable `RAW` routes to `_review/corrupted/` (applying Multi-Label Priority so higher-priority `_review/*` classifications take precedence).

---

## UC-06: Screenshots, Companion Cascade, Receipts & Memes Separation
**Phase:** `Phase 1 / M1.1` (OS-tag + mobile/desktop `.png` + cascade) & `M1.2` (VLM-enhanced + `_needs_date/` re-entry)  
**Goal:** Quarantine utility clutter (and its paired `.mov`/`RAW` companions) before Google Photos sync without falsely quarantining family `.jpg` photos from messengers, and catch deferred untagged `.jpg` screenshots once M1.2 activates.

- **Given** `_inbox/` contains an iOS `.png` (`1170x2532`, no Make/Model), a Mac Retina `.png` (`2560x1664`, no Make/Model), a file named `Знімок екрана 2026-12-01.jpg`, a Live Photo `.heic + .mov` (`ContentIdentifier`) whose still carries `EXIF:UserComment == "Screenshot"`, AND a `1080x1920` `.jpg` receipt waiting in `_needs_date/` from M1.1 alongside a `1080x1920` `.jpg` family photo from Telegram
- **When** Stage 3 runs in M1.1 (before Stage 4 companions, `screenshots > variants`, with companion cascade) and later `NeedsDateBatch` re-entry runs after M1.2 upgrade
- **Then** in M1.1, the mobile `.png`, Mac Retina `.png`, explicitly named screenshot, AND **both** the screenshot Live Photo `.heic` and its cascaded `.mov` route directly to `_review/screenshots/` (`DEC-024`, `DEC-033`, `AUD-002`—never leaking `.mov` into `<ARCHIVE_ROOT>`), while the untagged Telegram `.jpg` is **not** falsely quarantined by dimensions
- **And** upon M1.2 `NeedsDateBatch` re-entry (`Stage 2 → 3 → 4 → 5a → 6 [6a bursts → 6b global variants → 6c selection] → 7 → 8`, never running `Stage 5b` ahead of `Step 6a`, `DEC-023`, `DEC-041`), Stage 3 VLM catches the previously deferred `.jpg` receipt into `_review/screenshots/` before it can enter `<ARCHIVE_ROOT>`.

---

## UC-07: Filename Auto-Parse, Video XMP Wall-Clock, Approximate Dates, Overflow & Re-Entry
**Phase:** `Phase 1 / M1.1` (CLI + deterministic sort) & `M1.2` (VLM `DEC-022` buckets)  
**Goal:** Auto-recover valid filename dates & video `.xmp` dates, preserve existing `.xmp` metadata without touching `RAW`/`.avi` media, prevent `.xmp` collisions, handle `approx` ordering & `23:59:59` overflow cleanly, and re-run resolved `_needs_date/` batches through Stages `2..7` (skipping redundant Tier 2 re-analysis).

- **Given** `_inbox/` and `_needs_date/` contain:
  - (a) `WhatsApp Image 2026-12-01 at 19.02.11 (1).jpg`, `VID_20261201_190211.mp4` (stripped container tags, `user batch TZ = +02:00`), AND `clip_02.mp4 + clip_02.mp4.xmp` (`XMP:DateCreated = 2026-12-01T19:05:00` naive, no container tags)
  - (b) A standalone `DSC_0010.nef` + existing rated `DSC_0010.xmp` AND `clip_01.avi` (named `2026-12-01 (19-02-11).avi` via `filename_parsed`) sharing the exact same second `2026-12-01 (19-02-11)`, plus an edge `.png` where `exiftool` reports `unsupported tag/container`
  - (c) 50 undated photos in `NeedsDateBatch` (`a_02.jpg`, `a_01.jpg`, `a_10.jpg` testing M1.1 deterministic sort `filename seq → EXIF delta → mtime → natural name`) assigned `month_approx` (`2009-07`, where `folder_cursors` for `2009-07` holds `max_counter_seq = 20` and anchor `2009:07:01 23:59:50`, plus 1 legacy-corrupt `2025-12-31` EXIF file in folder ignored by anchor derivation while still reserving its counter, plus 1 duplicate of an archived photo inside the 50)
  - (d) 10 photos assigned `day_approx` (`2026-12-01`, M1.2 `midday` bucket `[13:00:00..17:59:59]` where `13:00:00` is occupied), 1 video in `day_approx` (M1.2 keyframe / `midday` fallback + `DEC-021` TZ localization), 1 `2000-01-01` user-confirmed photo, 1 `filename_parsed` `.jpg` confirmed (`confirm_existing`) despite `batch_outlier`, 1 `missing_date` item erroneously given `clock_shift`/`confirm_existing`, and 1 explicitly confirmed `1994` scan (`year_approx`, `--confirm-pre-1995`)
- **When** Stage 5 resolves dates, validates user input (`§4.2.1`, rejecting `clock_shift`/`tz_retag`/`confirm_existing` on `missing_date`), re-runs valid `NeedsDateBatch` items through `Stage 2 → 3 → 4 → 5a → 6 (6a → 6b → 6c) → 7 → 8` (skipping redundant Tier 2 re-check) before final numbering, and executes Stage 8
- **Then**:
  - `WhatsApp Image...`, `VID_20261201_190211.mp4`, and `clip_02.mp4` localize wall-clock time without hour shift (`2026-12-01 (19-02-11).mp4` writes `Keys:CreationDate = 2026:12:01 19:02:11+02:00` & UTC `MediaCreateDate = 2026:12:01 17:02:11`; `clip_02.mp4` keeps `19:05:00` local time via `DEC-043`)
  - `DSC_0010.nef` and `clip_01.avi` are **never** touched by `exiftool` (only `.tmp_staging/*.xmp`, preserving `DSC_0010.xmp` prior tags and writing explicit TZ offset to `2026-12-01 (19-02-11).avi.xmp`), archiving side-by-side without colliding (`DEC-029`, `DEC-043`); the edge `.png` falls back to `.xmp` (`....png.xmp`, `DEC-030`)
  - The 1 duplicate inside `2009-07` is filtered out *before* numbering so the remaining 49 sort deterministically, receive gapless `2009-07 (0021)`..`(0069)`, advance `folder_cursors` cleanly (`23:59:51..59`, then `2009:07:02 09:00:00` with warning per `DEC-027`, ignoring the `2025` outlier for anchor time), store `date_precision` solely in Library Index without touching `XMP:Description` (`DEC-026`), and never trigger false `<= 5s` `bursts`
  - `day_approx` items stay within `DEC-022` bucket bounds `[13:00:00..17:59:59]` skipping `13:00:00` (with `m1_default` separate from M1.2 `midday`), `2000-01-01` passes manual confirmation, the `confirm_existing` + `filename_parsed` `.jpg` runs **Stage 8 Step 3 Staged Write** (`date_source = filename_parsed`) instead of Direct Move (`AUD-001`), and the confirmed `1994` scan (`pre_1995_confirmed = true`) archives as `1994/1994 (0001).jpg` (`1994:01:01 09:00:00`).

---

## UC-08: Transactional Batch Rollback (`Batch Undo`) — `DEFERRED`
**Phase:** `Phase 2+ / DEFERRED` (`DEC-015`)  
**Goal:** Automated rollback of moved files and overwritten EXIF/XMP/QuickTime tags. *(In Phase 1, safety relies on `Dry-Run` staleness validation + non-overwriting crash-safe execution per `DEC-014`, `DEC-037`.)*

---

## UC-09: Bogus EXIF, Camera Clock Drift, Video TZ, `confirm_existing` & Web Chaos
**Phase:** `Phase 1 / M1.1`  
**Goal:** Catch corrupted/epoch dates, camera clock drift/timezone shifts, video UTC offsets, and web-export chaos before entering `<ARCHIVE_ROOT>`, and execute the full `confirm_existing` matrix (`DEC-039`).

- **Given** an `_inbox/` subfolder contains 80 December 2026 photos (majority `OffsetTimeOriginal = +02:00`), guest-camera photos with `1970-01-01`, `1904-01-01`, `1980-01-01 00:02:00`, `2099-01-01` (`> +24h`), `|DateTimeOriginal - CreateDate| > 24h` (and another valid `DateTimeOriginal` photo with zeroed secondary `CreateDate = 0000:00:00`), `|EXIF/XMP:DateCreated - filename| > 24h`, `2019-03-14` (`> 30d` outlier), `"unknown_camera"` 2019 outlier mixed among unknown-camera 2026 shots (plus enough `1970` Tier 1 items to verify Tier 1 exclusion from `batch_outlier` denominator), `+14:00` vs `-11:00` (`ΔH = 25h ∈ {±1..±26h}`) & `+04:00` timezone drift (with valid `GPSTimeStamp + GPSDateStamp` `<= 500 m` inside the same `dirname` vs a remote `> 500 m` GPS camera in the same `<= 48h` folder sub-window, 3 `+04:00` `"unknown_camera"` items excluded from outvoting 2 named `+02:00` cameras, an offsetless UTC `.mp4` excluded from voting `+00:00` in `tz_drift`, a `GPSTimeStamp` missing `GPSDateStamp`, and a `50/50` named-camera tie), web photos **and videos** (`Make/Model` absent, `|UTC primary - UTC XMP| > 60s`, incl. a `.mp4` carrying only `internal XMP:DateCreated`, AND a clean non-UTC video `Make/Model` absent whose UTC `MediaCreateDate` matches local `XMP:DateCreated` & `VID_...` filename in `+02:00` without false `web_export_chaos`, `DEC-047`), an `inherited_raw` `.jpg` routed to `_needs_date/` due to `batch_outlier`, a `RAW` `tag_discrepancy` without incoming `.xmp`, a legacy `.avi` carrying naive `RIFF:DateTimeOriginal` without `.xmp` (`DEC-048`), a second `exact` `.avi` already paired with a valid `+02:00` `.avi.xmp`, a legacy `.avi` with conflicting filename date (`confirm_existing`), and `.mov` videos (UTC `MediaCreateDate` + zeroed `TrackCreateDate = 0000:00:00` or secondary `1904-01-01 00:00:00` track ignored when `Keys:CreationDate` is valid, `MediaCreateDate` vs `TrackCreateDate` `> 24h` without `Keys:CreationDate`, `tag_discrepancy` between `Keys:CreationDate` and `MediaCreateDate`, plus explicit `Keys:CreationDate +09:00`)
- **When** Stage 5 runs
- **Then** the valid `DateTimeOriginal` photo with zeroed secondary `CreateDate`, the valid `QuickTime:CreationDate` video, the naive-`RIFF` `.avi` (localized in `DEC-021` TZ without shifting local hour and writing explicit-offset `.avi.xmp` via Staged Write without touching `.avi`), the `exact` `.avi` already holding a valid explicit-offset `.avi.xmp` (Direct Move), and the clean `+02:00` UTC/local-filename `Make/Model`-absent video proceed normally (no false `web_export_chaos`!); the UTC `.mov` converts via `DEC-021` and writes localized `Keys:CreationDate` while keeping `MediaCreateDate`/`TrackCreateDate` in UTC; the explicit `+09:00` video preserves `+09:00` (normalizing to UTC before `> 24h` conflict checks)
- **And** all Tier 1 and Tier 2 anomalies (`1970`, `1904`, `1980 00:02`, future, `>24h`, `2019` drift unaffected by Tier 1 items in denominator, `"unknown_camera"` outlier, web photos/videos `>60s` on normalized UTC/wall-clock, and strict-majority `+04:00` / `25h` TZ drift only within `dirname` + GPS `<= 500 m` clusters without `"unknown_camera"` outvoting named cameras, `> 500 m` GPS separation, missing `GPSDateStamp`, or `50/50` ties) route to `_needs_date/` preserving `original_inbox_folder` & `anomaly_reasons[]`
- **And** in `_needs_date/`, `confirm_existing` is rejected on `1970`/`1904`/`future`/`missing_date`/`zero_date`, `clock_shift (Δt)` preserves inter-shot seconds (`shifted_clock`), `tz_retag (target_tz)` preserves local wall-clock time & filename while updating offset tags (including previously missing offsets) and recomputing UTC container tags as `wall_clock - target_tz` (`DEC-052`), while valid `confirm_existing` (`DEC-039`): aligns `CreateDate`/`XMP:DateCreated` on photo `tag_discrepancy` & `web_export_chaos` via Staged Write; aligns container/UTC tags AND internal `XMP:DateCreated` (explicit TZ offset per `DEC-043`) under canonical `Keys → QuickTime → MediaCreateDate` priority on self-contained video `tag_discrepancy` / `web_export_chaos` via Staged Write (writing/updating `.xmp` only via `.tmp_staging/` for `.avi` without touching `.avi` binary); forces Staged Write for `inherited_raw`/`filename_parsed`/`internal_xmp`/`sidecar_xmp`/UTC-video items; archives confirmed `RAW` `tag_discrepancy` (no `.xmp`), `batch_outlier`, `tz_drift`, `pre_1995`/`epoch_reset` via Direct Move ONLY when no deferred write is needed; and re-runs resolved items strictly through `Stage 2 → 3 → 4 → 5a → 6 (6a → 6b → 6c) → 7 → 8`.

---

## UC-10: Initial & Incremental Read-Only Indexing of `<ARCHIVE_ROOT>`
**Phase:** `Phase 1 / M1.1` (`perceptual_hash` backfill in `M1.2`)  
**Goal:** Index 100k+ existing archive files read-only within `NFR-1` SLAs (`DEC-028`), handle unreadable archive files safely, preserve monotonic `folder_cursors`, and prune stale rows.

- **Given** `<ARCHIVE_ROOT>` contains ~100,000 existing media files (including `RAW`, paired `<canonical_stem>.<ext>.xmp`, unattached `.xmp`, canonical date/counter/`_01` paths, legacy unparsed paths, 1 corrupted file, `2009-07 (0020).avi` with `NULL` EXIF, and files deleted manually since last scan including `2009-07 (0019).jpg`)
- **When** Crash-Reconcile completes, `.agent.lock` is acquired, and read-only indexing runs in M1.1 (and incremental backfill runs on upgrade to M1.2)
- **Then** M1.1 populates `archive_items` (defaulting canonical day paths `YYYY-MM-DD (HH-MM-SS).<ext>` to `date_precision = exact` & `date_source = archive_path` unless finer provenance was already persisted), `folder_cursors` (`max_counter_seq = 20` reserved even though `2009-07 (0020).avi` has `NULL` EXIF, ignoring non-media `.xmp` stems), and `index_metadata.index_version` in `<= 15 min` (`<= 1.5 GB` RSS) without altering `<ARCHIVE_ROOT>`
- **And** paired `.xmp` updates `xmp_sha256` on parent rows (unattached `.xmp` logged/ignored read-only), the 1 corrupt archive file is logged with `pixel_hash = NULL` / `width = NULL` without aborting, non-matching historical paths record `date_precision = legacy_unparsed`, incremental re-scans prune deleted rows AND pull `folder_cursors.max_counter_seq` monotonically upward if manual `YYYY-MM (NNNN).*` additions appear in `<= 30s` **without rolling `folder_cursors` backwards**, and M1.2 backfills `64-bit perceptual_hash` (from embedded previews for `RAW`, leaving `perceptual_hash = NULL` on valid `RAW` without embedded preview).

---

## UC-11: Dry-Run Staleness Guard, Atomicity, Volume I/O Abort, Lock & Crash Recovery
**Phase:** `Phase 1 / M1.1`  
**Goal:** Prevent concurrent runs, silent overwrites, workspace drift, volume I/O misclassifications, and mid-batch crash data loss (including `_needs_date/` items).

- **Given** an approved `DryRunPlan` (`plan_token`, `TTL = 24h`) for `_inbox/` (targeting `_needs_date/` Stage 3/4/5a/5b/6 items too) or a `NeedsDateBatch` (`prior_execution_state = NEEDS_DATE`), alongside an unrelated user file `download.partial` and an interrupted run's stale `PLANNED` row + `.__agent_<uuid>.partial`
- **When** (a) a second process tries to plan/execute concurrently; OR (b) Finder adds `.DS_Store` (must NOT cause staleness abort!) vs an item in `DryRunPlan.source_scope` (incl. `Stages 5a`/`6b` `_needs_date/` items in `NeedsDateBatch`, strictly leaving `_inbox/` and unselected Stages `3`/`4` `_needs_date/` items untouched per `DEC-053`), `<ARCHIVE_ROOT>` `index_version`, or `plan_token` status changes before execution; OR (c) an unexpected `FileExistsError` occurs at a target path (incl. `DEC-030` `.xmp` fallback); OR (d) a paired `.xmp` has malformed XML or `exiftool` hits per-file corruption (possibly colliding inside `_review/corrupted/`) vs destination SSD disconnection (`EIO`/`ENOSPC`); OR (e) the process crashes during Stage 8 after committing `STAGED_METADATA_WRITTEN` (via `staged_tmp_path`/`staged_xmp_tmp_path`) or moving media before `.xmp` (or during Step 1 Direct Move on a `NeedsDateBatch` item or standalone `.xmp`, incl. a mismatched destination hash under `PRE_HASH_SAVED`)
- **Then** in (a), `.agent.lock` rejects concurrent run cleanly; in (b), `.DS_Store` is ignored, while any real `source_scope` drift aborts and requires re-planning (permitting `NeedsDateBatch` despite unrelated `_inbox/` edits); in (c), unexpected `FileExistsError` aborts immediately without overwriting (`DEC-037`)—leaving intact sources on disk so subsequent `Crash-Reconcile` rolls back the aborted row (`rollback_snapshot`) instead of deadlocking `DryRunPlan` regeneration (`AUD-002`)
- **And** in (d), malformed `.xmp` moves alone to `_review/corrupted/` keeping valid media, per-file header corruption FIRST persists updated `target_path`/`xmp_target_path`/`planned_action = QUARANTINE` in `staging_journal`, moves ONLY that item (media first + bound `.xmp` second) to `_review/corrupted/` with Staging Filename Collision suffixing (`__<sha256_prefix6>`, `_01`) and hash verification, unlinks `current_path`/`xmp_source_path`/`.tmp_staging/*`, and THEN commits `QUARANTINED` without `DEC-037` abort, whereas volume `EIO`/`ENOSPC` aborts Stage 8 immediately without misclassifying healthy items as corrupted
- **And** in (e), **Crash-Reconcile First** (Step 0) prunes stale uncommitted `PLANNED` rows, (Step 1) recovers missing target moves (media first, `.xmp` second) from persisted `staged_tmp_path`/`staged_xmp_tmp_path`/`current_path` under `STAGED_METADATA_WRITTEN` after hash checks (safely rolling back if a destination hash mismatch occurs while intact sources remain on disk after `DEC-037` abort; alerting only if source is missing/altered), (Step 2) verifies both `MEDIA` and `STANDALONE_XMP` targets under `PRE_HASH_SAVED`—rolling back safely when sources are intact on `DEC-037` collision or aborting with conflict alert if source is compromised, completing `ARCHIVED`/`QUARANTINED`/`NEEDS_DATE` (updating both `current_path` & `xmp_source_path`) if matched, or rolling incomplete moves back using `rollback_snapshot` to `prior_execution_state = NEEDS_DATE` (restoring `current_path`, `xmp_source_path`, `resolved_timestamp`, `date_*`, `counter_seq`, `pre_1995_confirmed`, and clearing `target_path`/`plan_token`), and (Step 3) *only after Steps 1–2* prunes unreferenced `.tmp_staging/*` and `.__agent_<uuid>.partial` **without deleting user `download.partial`** (`DEC-044`), before any `<ARCHIVE_ROOT>` scan.

---

## UC-12: Guardrails Boundary Enforcement, Non-Overlap & `PolicyError` Clamps
**Phase:** `Phase 1 / M1.1` (Guardrails) & `M1.2` (Preference Memory)  
**Goal:** Enforce mutual root non-overlap, sandbox allowlists, zero LLM delete tools, immutable quarantine rules, and fail-fast `PolicyError` on out-of-range Preference Memory.

- **Given** `<ARCHIVE_ROOT>` and `<STAGING_ROOT>` are configured as nested/equal paths, OR a caller attempts out-of-sandbox access / deletion, OR a CLI `prefs set` / Agent tool call attempts to write `blur_laplacian_threshold = 0` / `variant_similarity_threshold = 1.01` or archive variants directly into `<ARCHIVE_ROOT>`
- **When** the `Guardrails/Permissions` layer validates configuration, tool calls, and memory writes/reads
- **Then** nested/overlapping roots, out-of-sandbox paths, and deletions fail immediately with a policy error, out-of-range Preference Memory writes fail fast with `PolicyError` (and persisted reads defensively clamp to `[min, max]` bounds per `DEC-036`, `DEC-042`), CLI `prefs show`/`reset` respect bounds, and quarantine/safety invariants (`DEC-003`, `DEC-004`, `DEC-005`, `DEC-014`, `DEC-032`, `DEC-037`) remain immutable.

---

## UC-13: Natural-Language Agent Execution & Preference Memory Lifecycle (`FR-7`)
**Phase:** `Phase 1 / M1.2`  
**Goal:** Execute user-tailored curation requests via natural language using Headless Core API and confirmation-gated Preference Memory (`DEC-050`).

- **Given** the user stored a valid preference via CLI `prefs set blur_laplacian_threshold 140.0` (within clamp bounds) AND asks the Agent to tune/reset sensitivity (e.g., *"Set variant similarity threshold to 0.88 and reset exposure ratio"*)
- **When** the user asks via CLI/agent: *"Organize new photos from `_inbox/` using UTC+2 batch timezone for videos and show me the dry-run plan"* or asks the Agent to update/reset Preference Memory
- **Then** any Agent `set_preference` / `reset_preference` call MUST first pause and obtain explicit user confirmation before persisting into Episodic Memory (`DEC-050`, failing fast with `PolicyError` if outside bounds), while the Agent/Executor invokes typed Headless Core calls (`DryRunPlan` + `plan_token`), applies the clamped thresholds while preserving all `_review/*` quarantine policies (`DEC-032`), emits `ProgressEvent` updates, presents the `DryRunPlan` summary, and waits for all-or-nothing approval (`DEC-034`).
