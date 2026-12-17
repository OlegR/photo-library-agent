# Intent Baseline (Canonical Stakeholder Snapshot)

**Version:** `v1.10`  
**Last Updated:** `2026-12-17`  
**Rule:** Only stakeholder-confirmed goals, constraints, and amendments live here. Agents must never silently invent or alter business intent.

---

## 1. Dual Project Purpose (v1.0)

1. **Practical Goal:** Automate organizing a personal/family photo and video library (~100,000 objects dating from 2008 to present: family smartphones, old cameras, digitized 8mm film, external friend/holiday/social-media shares).
2. **Professional / Portfolio Goal:** Learn professional AI-agent engineering and build a commercial-grade portfolio project demonstrating modern Agent-driven SDLC, clean interfaces, and verifiable reliability.

---

## 2. Core User Constraints & Architectural Expectations (v1.0)

1. **Local AI Execution:** Must run with a **local model (LLM/VLM)** on macOS (privacy-first, no external cloud vision dependency for personal photos).
2. **Modular Layered Boundaries:** Clear separation between `User (UI) → Agent/Executor → Guardrails/Permissions → Tools (Facade/Sandbox) → LLM`, wired via explicit interfaces where permissions and guardrails can be enforced and UI/tools can evolve independently.
3. **Performance at 100k+ Scale:** Must handle ~100,000+ photos and videos efficiently across diverse legacy and modern formats.
4. **Memory Question:** Clarify and design agent memory where genuinely needed (e.g., library state and user rules/preferences).
5. **Extensible Interface:** UI format is kept open/extensible so new capabilities can be added over time without reworking the core.

---

## 3. Stakeholder-Confirmed Domain Rules & Delivery Priority (v1.1–v1.10)

1. **Phase 1 Priority ("Stop Manual Catalog Updates First"):**
   - The catalog already exists. The immediate Phase 1 objective is to replace the manual ingestion workflow (merging family phone + external dumps → XnView Import & Sort → XnView Batch Rename → manual duplicate/screenshot cleanup → manual date fixing) **before** tackling historical 100k archive cleanup or local search.
   - Each Agile milestone (M1.1, M1.2) must be usable in production: M1.1 delivers the full deterministic XnView replacement (+ deterministic screenshot filtering) with read-only `<ARCHIVE_ROOT>`, accepting the temporary absence of VLM blur/burst filtering until M1.2.
   - Phase 1 interface is **CLI + Headless Core API**; GUI choices (Web UI / native app) are deferred.
2. **Safety & Execution Model (v1.2–v1.9):**
   - Mandatory **`Dry-Run` preview + explicit all-or-nothing batch confirmation** before any file/metadata mutation; any unexpected `FileExistsError` during execution immediately aborts and requires re-planning (no silent overwrites or suffix drift).
   - Full transactional `Batch Undo` (including EXIF rollback) is deferred as a future improvement.
   - Never permanently delete user media; quarantine rejected items into global folders outside Google Photos sync (`_review/duplicates/`, `_review/variants/`, `_review/bursts/`, `_review/low_quality/`, `_review/screenshots/`, `_review/corrupted/`, `_review/unsupported/`). Only OS metadata junk (`.DS_Store`, AppleDouble `._*`, `Thumbs.db`) and resulting empty `_inbox/` subdirectories may be automatically unlinked post-batch, while cross-volume temp files use `.__agent_<uuid>.partial` so non-agent files are never touched (`DEC-044`). In Phase 1, `_review/*` is a one-way exit queue handled manually in Finder/XnView (two-way return/re-dedup deferred).
   - M1.2 Episodic Preference Memory may tune numeric sensitivity thresholds only within preliminary Guardrails `min/max` clamp ranges (failing fast with `PolicyError` on out-of-range writes, plus defensive read clamping; calibrated during M1.2 offline eval sandbox)—it **cannot** override quarantine rules to place variants/low-quality items into `<ARCHIVE_ROOT>`. Users can view, update, and reset Preference Memory via CLI (`prefs show/set/reset`) or natural-language Agent tools **with mandatory explicit user confirmation before any Agent mutation persists** (`DEC-050`).
3. **Google Photos Sync Protection:**
   - `<ARCHIVE_ROOT>` is auto-synced to Google Photos. Pre-sync filtering and date fixes run in `<STAGING_ROOT>` **before** files enter `<ARCHIVE_ROOT>`.
   - Existing `<ARCHIVE_ROOT>` is strictly **read-only** in Phase 1 (even if an incoming `pixel_exact` duplicate carries richer EXIF—route incoming copy to `_review/duplicates/` for Phase 2; if a legacy `RAW`/Live `.mov` already sits in `<ARCHIVE_ROOT>`, archive an incoming paired `.jpg`/`.heic`/`.heif` normally—exempting archived `RAW` matches in M1.2 `Step 6b` per `DEC-051`—and defer old pair cleanup to Phase 2).
   - M1.1 screenshot detection quarantines only explicit OS screenshot tags/prefixes or non-camera `.png` files matching mobile **or** desktop screen dimensions; untagged `.jpg` photos (e.g., from messengers) are preserved for M1.2 VLM so family photos are not misrouted.
4. **Precision-Matched Folder, Format & Companion Conventions (v1.2–v1.8):**
   - Day known: `<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>).<ext>`.
   - Month known only: `<YYYY>/<MM Місяць>/<YYYY-MM> (<NNNN>).<ext>`.
   - Year known only: `<YYYY>/<YYYY> (<NNNN>).<ext>`.
   - No ad-hoc season folders (e.g., never `"2009 Літо"`).
   - Videos follow the exact same folder/naming rules as photos. Supported formats are explicitly locked to `.jpg/.jpeg/.heic/.heif/.png/.tiff/.tif/.cr2/.nef/.arw/.dng` and `.mov/.mp4/.avi/.m4v/.3gp/.mpg/.mpeg` (plus paired `.xmp`); `.webp`, `.gif`, other camera/video extensions, and any file whose magic-bytes container differs from its extension (even if both formats are supported, e.g., `.png` saved as `.jpg`) route to `_review/unsupported/` in Phase 1 (`DEC-046`).
   - Same-second distinct shots (e.g., multiple phones/angles) receive suffixes (`_01`, `_02`).
   - Apple Live Photo motion `.mov` clips and paired camera `RAW` files (`RAW+JPEG` and ProRAW `.dng+.heic`) are quarantined to `_review/variants/` (in M1.1, `RAW+JPEG` matches strictly within same folder + stem, inheriting valid capture date from the paired `RAW` if the `.jpg` lacks EXIF; cross-folder & archive `RAW+JPEG` matching activates in M1.2 with `perceptual_hash`; screenshot companions cascade to `_review/screenshots/`).
   - `.xmp` sidecars always stay attached to their parent file in `_needs_date/` and `_review/*`; when archiving into `<ARCHIVE_ROOT>`, `.xmp` is archived as **`<canonical_stem>.<ext>.xmp`** **only** for `RAW`, `.avi`/`.mpg`/`.mpeg`, and `exiftool`-fallback edge files (`.png`/`.3gp`), while `.xmp` from self-contained `.jpg`/`.heic`/`.mov`/`.mp4` moves to `_review/unsupported/` (reading only `XMP:DateCreated` if EXIF is absent, without importing non-temporal tags into self-contained `exact` media). In `RAW+JPEG+<stem>.xmp`, `<stem>.xmp` binds to the `RAW` file.
5. **Duplicates, Quality & Pipeline Progression (v1.2–v1.10):**
   - Detect byte-exact duplicates, pixel-exact duplicates with corrupted/divergent metadata, resized/social-media-edited variants (matched globally across archive, `_needs_date/`, & `_inbox/` regardless of capture date; standalone `RAW` loses equal-resolution ties against `HEIC/PNG/TIFF > JPEG > RAW`), and M1.2 burst series within the active batch (`<= 5s`, selecting the single "best" shot into archive, rest to `_review/bursts/`, running intra-batch burst clustering before global variants; if individual burst frames match `<ARCHIVE_ROOT>` `>= 0.90`, only matched frames go to `_review/variants/` while remaining frames still select a keeper). Incoming `_inbox/` items also deduplicate against items waiting in `_needs_date/`.
   - Flag blurry, dark/overexposed, and badly framed shots (e.g., cut-off heads; for standalone `RAW` in M1.2 `Stage 7`, evaluate `bad_framing` via embedded preview and evaluate `blur`/`exposure` only when the embedded JPEG preview has `longest_edge >= 1024px` per `DEC-049`), plus separate screenshots/receipts/memes into `_review/screenshots/`.
   - Items resolved in `_needs_date/` (including `confirm_existing` + `--confirm-pre-1995`, and `tz_retag (target_tz)` preserving local wall-clock time while updating offset + UTC container tags per `DEC-052`) re-enter full pipeline checks (duplicates, clutter/screenshots, companions scoped to selected `NeedsDateBatch` per `DEC-053`, variants, bursts, low_quality, and `Dry-Run`) before entering `<ARCHIVE_ROOT>`.
6. **Dates, Anomalies, Video TZ, Provenance & SLAs (v1.2–v1.9):**
   - If EXIF is missing but filename contains a valid timestamp, auto-parse it, validate for anomalies, and write metadata via `exiftool` (interpreting naive video filename timestamps, naive video `XMP:DateCreated`, and naive legacy `.avi`/`.mpg`/`.mpeg` container/`RIFF:DateTimeOriginal` timestamps as local wall-clock time in `DEC-021` timezone without shifting local time; writing explicit TZ offset into video `.xmp` sidecars via Staged Write unless `.avi`/`.mpg`/`.mpeg` already arrives with a valid explicit-offset `.xmp` per `DEC-048`).
   - Two-tier anomaly detection with canonical Phase 1 Tier 2 thresholds (`> 24h` tag/filename mismatch, `> 60s` web-export chaos extended to both photos and videos, `>= 5` valid dated items / `>= 80%` 14-day cluster / `> 30d` drift, `<= 48h` / `<= 500 m` `AND`-filtered within `dirname` / `±5 min` integer-hour TZ drift). Pre-1995 analog/8mm scan handling is deferred to Phase 2.
   - Lossless `exiftool` write-back applies to supported self-contained formats; `.avi`/`.mpg`/`.mpeg` and `RAW` never run `exiftool` on the media file itself (only `.tmp_staging/*.xmp` sidecar + filename + Library Index); if `exiftool` rejects an unsupported tag/container (`.png`/`.3gp`), automatically fall back to `.xmp` sidecar + archive, while file-specific corruption quarantines to `_review/corrupted/` and volume-level I/O failures abort execution safely. `date_precision` is stored exclusively in Library Index (never overwrite `XMP:Description`).
   - `confirm_existing` aligns secondary tags (`CreateDate`/`XMP:DateCreated`, or video UTC tags) on `web_export_chaos` and `tag_discrepancy` via Staged Write, executes Staged Write whenever `filename_parsed`/`XMP:DateCreated`-only/UTC-video needs writing, and archives `RAW` `tag_discrepancy`, `batch_outlier`, `tz_drift`, confirmed `< 1995`/`1980`/`2000`, and filename-only mismatches via Direct Move when no metadata write is needed.
   - Video UTC timezone priority: `user batch timezone → video GPS timezone → macOS host timezone` (applying `user batch timezone` only to UTC/naive tags unless explicit `Δt` override).
   - Approximate-date batches require unique identifiers, chronological ordering from daytime to evening (metadata cues + M1.2 VLM buckets starting at `09:00` / `13:00` / `18:00` / `20:00` / `22:00`), continuation of both counter `<NNNN>` and synthetic EXIF timestamps across repeated imports into the same folder, and deterministic overflow (`+1s`, then `+1 day` anchor).
   - Target SLAs & Quality Benchmarks: initial 100k read-only index `<= 15 min` (`pixel_hash` on standard decoded images only; `perceptual_hash` added incrementally in M1.2), incremental rescan `<= 30s`, peak RSS `<= 1.5 GB`; M1.2 offline eval targets: clutter/screenshots `Precision >= 95%, Recall >= 85%`, low-quality `Precision >= 90%, Recall >= 80%`, variants `Precision >= 95%, Recall >= 85%`.

---

## 4. Approved Change Requests (Delta Log)

| Version | CR ID | Summary | Decision Refs |
| :--- | :--- | :--- | :--- |
| `v1.0` | Initial | Core problem, 100k scale, local AI, layered guardrails architecture | `DEC-001`..`DEC-003` |
| `v1.1` | Pre-CR Baseline | Phase 1 ingestion-first focus, precision-matched folders/counters, Google Photos sync separation, 2-tier date anomalies, `exiftool` write-back | `DEC-004`..`DEC-012` |
| `v1.2` | Audit-1 HITL Resolution | Settled HITL decisions `AUD-001`..`AUD-014`: CLI-first Phase 1, Dry-Run without EXIF Undo in Phase 1, one-way `_review/*` (`_review/bursts/`), Live Photo `.mov`/RAW quarantine, `.avi`/RAW `.xmp` policy, filename auto-parse, video TZ priority, M1.1 Agile `ACCEPTED_RISK`, `< 1995` deferred | `DEC-013`..`DEC-022` |
| `v1.3` | Audit-2 HITL Resolution | Settled Round 2 HITL decisions: global variant search & `_needs_date/` pipeline re-entry, safe M1.1 PNG/tag screenshot filter, paired `.xmp` & archive companion matching, UTC/naive-only TZ priority, `.webp`/`.gif` excluded, index-only `date_precision` & `23:59:59` overflow, NFR SLAs & M1.2 `perceptual_hash` | `DEC-023`..`DEC-028` |
| `v1.4` | Audit-3 HITL Resolution | Settled Round 3 HITL decisions: `.xmp` archival & `RAW+JPEG` binding (`DEC-029`), `exiftool` fallback vs corrupt (`DEC-030`), locked Phase 1 format allowlist (`DEC-031`), immutable quarantine boundaries for Preference Memory (`DEC-032`), mobile+desktop `.png` + ProRAW `.dng+.heic` (`DEC-033`), all-or-nothing `Dry-Run` + `_inbox/`↔`_needs_date/` dedup (`DEC-034`) | `DEC-029`..`DEC-034` |
| `v1.5` | Audit-4 HITL Resolution | Confirmed `DEC-022` `day_approx` bucket bounds (`09:00/13:00/18:00/20:00/22:00`), collision-safe `<canonical_stem>.<ext>.xmp` (`DEC-029` amended), reverse archive companion policy (`DEC-035`), M1.2 Recall targets + Guardrails clamp ranges (`DEC-036`), abort on unexpected `FileExistsError` (`DEC-037`), canonical Tier 2 numeric thresholds (`DEC-038`) | `DEC-022`, `DEC-029`, `DEC-035`..`DEC-038` |
| `v1.6` | Audit-5 HITL Resolution | Added `_needs_date/` `confirm_existing` + `--confirm-pre-1995` (`DEC-039`), date-only read from `.xmp` for self-contained media (`DEC-040`), standalone `RAW` loses equal-area variant ties & batch-only M1.2 `bursts` (`DEC-041`), preliminary Guardrails clamps calibrated on M1.2 eval sandbox (`DEC-036` amended) | `DEC-036`, `DEC-039`..`DEC-041` |
| `v1.7` | Audit-6 HITL Resolution | Expanded `confirm_existing` matrix for `web_export_chaos`, video `tag_discrepancy`, and `RAW` (`DEC-039` amended), fail-fast `PolicyError` + defensive read clamp on out-of-range Preference Memory (`DEC-042`), wall-clock interpretation + explicit-offset writes for video `XMP:DateCreated` (`DEC-043`) | `DEC-039`, `DEC-042`, `DEC-043` |
| `v1.8` | Audit-7 HITL Resolution | Authorized OS junk unlink + `.__agent_<uuid>.partial` prefix (`DEC-044`), M1.1 same-folder `RAW+JPEG` + EXIF inheritance onto undated `.jpg` (`DEC-045`), strict magic-byte mismatch quarantine (`DEC-046`), `AND`-filtered GPS `<=500m` inside `dirname` + video `web_export_chaos` (`DEC-047`), partial burst archive match routes only matched frame(s) (`DEC-041` amended) | `DEC-041`, `DEC-044`..`DEC-047` |
| `v1.9` | Audit-8 HITL Resolution | Added `RIFF:DateTimeOriginal` + naive wall-clock TZ & `.xmp` explicit-offset write for `.avi`/`.mpg`/`.mpeg` (`DEC-048`), standalone `RAW` Stage 7 `bad_framing` + `>= 1024px` preview guard (`DEC-049`), CLI + confirmation-gated Agent lifecycle for M1.2 Preference Memory (`DEC-050`) | `DEC-048`..`DEC-050` |
| `v1.10` | Audit-9 Stop-Rule Closure (Variant 1) | Closed remaining 3 Pass-9 items via stakeholder-approved Stop Rules (`GEMINI.md §4`): preserved archived-`RAW` exemption in M1.2 `Step 6b` (`DEC-051`), locked `tz_retag` wall-clock semantics (`DEC-052`), and locked strict `NeedsDateBatch` isolation for Stages 3–4 (`DEC-053`) | `DEC-051`..`DEC-053` |
