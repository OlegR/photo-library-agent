# Verification, Benchmark & Offline Evaluation Plan (`EVALS.md`)

**Status:** `v1.1 (M1.1 + M1.2 Benchmarks Settled)`  
**Upstream Contracts:** [prd.md §5 NFR-1..NFR-4](../requirements/prd.md), [use_cases.md](../requirements/use_cases.md), [TECH_SPEC.md](TECH_SPEC.md), [ADR-004](adr/ADR-004-perceptual-hash-and-quality-metrics.md), [ADR-005](adr/ADR-005-local-vlm-provider-8gb-apple-silicon.md), `DEC-028`, `DEC-036`, `DEC-049`

---

## 1. Definition of Done (Code DoD) & Public-Repo CI Gates

Because `photo-library-agent` is a **Public** GitHub repository (`OlegReshetnyak/photo-library-agent`), every Pull Request MUST pass automated quality, safety, and privacy gates before merge.

### 1.1 Mandatory PR Gate Matrix (`.github/workflows/ci.yml`)

| Gate | Command / Mechanism | Runner(s) | Pass Condition |
| :--- | :--- | :--- | :--- |
| **Formatting** | `uv run ruff format --check src tests scripts` | `ubuntu-latest` | 0 formatting diffs |
| **Linting & Import Rules** | `uv run ruff check src tests scripts` | `ubuntu-latest` | 0 errors/warnings |
| **Static Type Safety** | `uv run mypy --strict src` | `ubuntu-latest` | 0 type errors |
| **Unit & Integration Suite** | `uv run pytest -q` (with real `exiftool` and `ffmpeg`/`ffprobe` installed) | `ubuntu-latest` (PR gate) + `ext4 -O casefold` APFS-parity pass + local macOS M1 (`./scripts/local_verify.sh`) | 100% pass; zero personal binary media in repo |
| **Native macOS Scheduled / Release Check** | `macos-ci.yml`: `uv run pytest -q` + `privacy_check.py` | `macos-15` (`workflow_dispatch`, nightly `schedule`, `v*` tags) | Non-blocking PR signal; 100% pass on release tags |
| **Public-Repo Privacy Guard** | `.github/workflows/privacy-guard.yml` (`gitleaks` + `python3 scripts/privacy_check.py`) + local `.githooks/pre-commit` & `.githooks/pre-push` | `ubuntu-latest` | 0 tracked media/sidecar/`.db`/`.db-wal`/`.db-shm`/`.db-journal`/`.sqlite*`/`.agent.lock`/`.tmp_staging`/`.__agent_*.partial`/`.env` files; 0 leaked secrets/PII/paths |

*(Note: Real APFS/case-insensitive collision & Cyrillic filename semantics are verified continuously in PR CI via the loopback `ext4 -O casefold` step, natively on the primary Apple Silicon M1 workstation via `./scripts/local_verify.sh`, and asynchronously on `macos-15` in `macos-ci.yml`.)*

---

## 2. Milestone 1.1 Deterministic Verification Matrix

All automated `pytest` tests generate synthetic images, containers, XMP files, and ExifTool metadata dynamically inside `tmp_path` (`tests/fixtures/` contains pure Python generators only).

### 2.1 Functional Traceability (`UC-01`..`UC-12`)

| Test Suite | Covered Specs | Critical Assertions |
| :--- | :--- | :--- |
| `test_architecture_imports.py` | `DEC-002`, `DEC-003`, `ADR-003` | AST/import inspection verifies `cli/` and M1.2 `agent/` never import `sqlite3`, `db/*`, `tools.fs_tx`, `tools.exiftool_adapter`, `tools.media_decoder`, `os.unlink`, or `os.replace`, and `agent/` exposes zero delete/shell tools. |
| `test_magic_bytes_and_xmp.py` | `UC-01`, `UC-03(a)`, `DEC-029`, `DEC-046` | All 18 allowed extensions pass; `.webp`-as-`.jpg` and `.png`-as-`.jpg` route to `_review/unsupported/` without renaming; 0-byte/corrupt & Pillow `MAX_IMAGE_PIXELS` decompression bombs route to `_review/corrupted/`; `<stem>.<ext>.xmp` beats `<stem>.xmp`; `RAW` beats `JPEG`; case-insensitive & NFD/NFC pairing (`DSC_001.JPG + dsc_001.xmp`); ambiguous non-RAW `<stem>.xmp` → `_review/unsupported/`; malformed XML & XXE entity-expansion `.xmp` safely isolated to `_review/corrupted/`. |
| `test_staging_collisions.py` | `domain_rules §3`, `AUD-008`, `ARCH-007` | Flat `_needs_date/` / `_review/*` collisions append `__<sha256[:6]>` and `_01` (including case-only collisions `Photo.jpg` vs `photo.jpg` via `NFC().casefold()` for APFS parity); bound `.xmp` inherits `<parent_staging_stem>.<parent_ext>.xmp` (`DSC_001.nef.xmp` vs `DSC_001.jpg.xmp`) with full `__<sha6>`/`_01` on `.xmp` collision; discarded `.xmp` preserves original filename in `_review/unsupported/`. |
| `test_dedup_exact_pixel.py` | `UC-02`, `DEC-004`, `DEC-034`, `ADR-004` | `byte_exact` & `pixel_hash_v1` (orientation-normalized + RGBA-over-black); `<ARCHIVE_ROOT>` stays read-only (`richer_exif_for_phase2 = True`); Stage 5a resolves `_inbox/` ↔ `_needs_date/` correctly based on clean vs Tier 1/2 timestamp; RAW skips `pixel_hash`. |
| `test_m11_screenshots_companions.py` | `UC-03`, `UC-06`, `DEC-024`, `DEC-033`, `DEC-045` | `UserComment`, `Software`/`CreatorTool`, prefixes, mobile+desktop `.png` dims → `_review/screenshots/` (+ cascaded Live `.mov` / `RAW`); Apple `ProRAW` (`Apple:ImageCaptureType == 1`) & untagged messenger `.jpg` preserved; same-folder `RAW+JPEG` (`ProRAW .dng+.heic`) quarantines `RAW`, inherits valid non-Tier-1 `RAW` date onto undated `.jpg` (`inherited_raw`), blocks `1970` Tier 1 inheritance, rejects cross-folder/conflicting `Make`/`Model`/aspect-ratio pairs. |
| `test_dates_anomalies_tz.py` | `UC-07`, `UC-09`, `DEC-019`, `DEC-021`, `DEC-038`, `DEC-043`, `DEC-047`, `DEC-048` | Strict calendar filename parsing; video UTC conversion (`batch_tz → GPS → host`); naive video `XMP:DateCreated` & naive `.avi`/`.mpg`/`.mpeg` `RIFF:DateTimeOriginal` wall-clock preservation; zeroed `CreateDate`/`TrackCreateDate` & secondary `1904` ignored when primary valid; Tier 1 (`1970`, `1904`, `1980 00:02`, `future`, `pre_1995`); Tier 2 (`tag_discrepancy`, photo+video `web_export_chaos`, `batch_outlier` w/ Tier 1 exclusion, `tz_drift` `<= 48h` + `<= 500 m` Haversine AND-filter + no UTC `MediaCreateDate` false vote + no `"unknown_camera"` outvoting named cameras + `50/50` tie). |
| `test_needs_date_actions.py` | `UC-07`, `UC-09`, `DEC-039`, `DEC-052`, `DEC-053` | `assign_date`, `assign_approx`, `clock_shift`, `tz_retag` (wall-clock preserved, offset & UTC recomputed), `confirm_existing` full Direct Move vs Staged Write truth table + `--confirm-pre-1995`; Stage 3 & Stage 4 strict `NeedsDateBatch` scope (`DEC-053`); `month_approx`/`year_approx` `folder_cursors` continuity & `23:59:59` overflow (`DEC-027`); `day_approx` `m1_default` slot skipping (`DEC-022`). |
| `test_archive_indexer.py` | `UC-10`, `domain_rules §4.4`, `ARCH-014` | Canonical path parsing, `legacy_unparsed`, `xmp_sha256` binding (and strictly `archive_items.xmp_sha256 IS NULL` when a self-contained item's `.xmp` routes to `_review/unsupported/`), corrupt archive item logging without abort, monotonic `folder_cursors.max_counter_seq` even on external deletion & `NULL` EXIF `2009-07 (0020).avi`, incremental rescan skipping unchanged `(size, mtime_ns)`. |
| `test_guardrails_policy.py` | `UC-12`, `DEC-005`, `DEC-037` | Equal/nested `<ARCHIVE_ROOT>` & `<STAGING_ROOT>` rejected; `<DATA_ROOT>` inside `<ARCHIVE_ROOT>` rejected; `PlanToken` 24h TTL, `index_version` drift, `source_scope` `(size, mtime_ns)` drift (ignoring `.DS_Store`), `NeedsDateBatch` unaffected by unrelated `_inbox/` changes. |
| `test_m12_cr001_cr002_ux.py`, `test_exiftool_adapter.py`, `test_run_evals.py` | `TECH_SPEC §3.3, §5.2`, `DEC-014` | `Typer CliRunner` tests (`ingest`, `needs-date resolve`, `apply`, `--json`, exact exit codes `0/2/3/4/5`), `ExifTool` `-stay_open` arg-injection & batch RAW fallback safety, and offline Track A–E eval harness verification. |

### 2.2 Crash-Recovery & Fault-Injection Suite (`UC-11`)

Dedicated deterministic fault-injection hooks in tests simulate crashes and OS errors at every critical transition:
1. Crash after `PLANNED` → Step 0 prunes stale rows cleanly.
2. Crash after `PRE_HASH_SAVED` (`MEDIA` & `STANDALONE_XMP`, `prior_execution_state = NULL` and `NEEDS_DATE`) before move, after media move before `.xmp` move, and after move before DB commit → Step 2 completes or cleanly restores `rollback_snapshot`.
3. Crash after `STAGED_METADATA_WRITTEN` (self-contained media, `RAW`/`.avi` `.xmp` with both `original_xmp_sha256` & `post_edit_xmp_sha256`, and `DEC-030` `.png`/`.3gp` dynamic fallback preserving existing `XMP:Rating` and cleaning aborted `.tmp_staging` media temp) → Step 1 preserves any valid already-placed `target_path`, completes move of missing destinations (media first if missing, `.xmp` second), handles crash after both moves prior to `unlink`/commit, and commits `ARCHIVED` without re-running `exiftool`.
4. `DEC-037` unexpected `FileExistsError` on destination: (a) collision directly on `target_path` against an external file having identical SHA-256 resets `media_target_placed = 0` without deleting the pre-existing file; (b) collision on `xmp_target_path` after `target_path` was placed (`media_target_placed = 1`, including `RAW`/`.avi` where `.xmp` was edited) unlinks orphan `target_path` leaving intact sources (`original_sha256` & `original_xmp_sha256`); subsequent `Crash-Reconcile` (`AUD-002`) unlinks `.tmp_staging` artifact and restores `rollback_snapshot` without conflict-alert deadlock or `<ARCHIVE_ROOT>` orphan pollution.
5. `AUD-003` Stage 8 per-file `FileCorruptedError` (including collision inside `_review/corrupted/` against existing files and active `DryRunPlan` targets) → persists `_review/corrupted/` plan, moves media+`.xmp`, unlinks source **before** committing `QUARANTINED`, continues remaining batch; vs `ENOSPC` / `EIO` / `EROFS` → immediate abort without misrouting healthy files.
6. Cross-volume `EXDEV` simulation → writes `.__agent_<uuid>.partial`, verifies hash, cleans `.__agent_*.partial` in Step 3 while strictly preserving unrelated user `download.partial` (`DEC-044`), and unlinks `.DS_Store`/AppleDouble `._*`/`Thumbs.db`/empty `_inbox/` dirs strictly after successful batch.

### 2.3 Milestone 1.2 Deterministic Logic & Agent Guardrails Suite

| Test Suite | Covered Specs | Critical Assertions |
| :--- | :--- | :--- |
| `test_phash_and_quality_metrics.py`, `test_vlm_provider.py`, `test_guardrails_policy.py` | `ADR-004`, `ADR-005`, `DEC-049` | Deterministic `phash_dct64_v1`, `chunk_size <= 32` Hamming search, 3×3 reflect Laplacian `blur` (`<= 1024px` downscale-only), Rec.601 non-gray `exposure`, `DEC-049` RAW `< 1024px` vs `>= 1024px` vs absent/corrupt preview, loopback URL + DNS pinning, ambient proxy bypass, HTTP redirect block, preference clamp/DB-tamper recovery, prompt-injection filename fencing. |
| `test_m12_intelligence_pipeline.py` (Stage 2) + Stage 3 `AgentExecutor` tests (`test_m12_vlm_agent_lifecycle.py`) | `UC-03`..`UC-13`, `DEC-035`, `DEC-041`, `DEC-042`, `DEC-050`, `DEC-051`, `DEC-054` | Stage 2 pipeline tests cover `photo_of_screen` (`#9`) vs background-TV, cross-folder/archive `RAW+JPEG` & `DEC-051` exempt archived-`RAW`, `Step 6a->6b->6c` (`DEC-041` partial burst + external bridge, `SubSecTimeOriginal` tie-sort, format priority, `DEC-054` `manual_mtime` exclusion), `Stage 7` quality + `VLM` fallbacks, `Stage 7b` daytime VLM buckets + `FFmpeg` keyframes, and `NEEDS_DATE_REENTRY` variants/clutter; Stage 3 adds `prefs show/set/reset`, `AgentExecutor` confirmation pause before `commit_preference_change`. |
| `test_m12_cr001_cr002_ux.py` | `UC-07`, `UC-12`, `DEC-054`, `DEC-055` | M1.2 `CR-001` & `CR-002` suite: `use_mtime` (`--use-mtime` w/ raw UTC & localized `1970`/`1904`/future/`<1995` guards, `filter_needs_date_items` `out_of_range` `st_mtime` guard, `manual_mtime` provenance, `EXDEV` mtime preservation, `Stage 4` `DEC-045` non-overwrite, `Stage 8` Staged Write, non-empty `value` rejection), `--library`/`--incoming` + `--archive-root`/`--staging-root` alias parity, same-tier conflict rejection vs CLI overriding envvars, cross-library `--library` isolation without `profile.data_dir`/`batch_tz` leak, `setup` (`--yes`/confirm on missing library & overwrite, `--clear-tz`, `--json` fail-fast) & `config show` (`configured: false` exit `0`), auto-derived OS app-data `data_dir` + legacy `./sandbox/data/library.db` stderr warning, fail-fast `PolicyError` when unconfigured, `v1 → v2` atomic migration under `BEGIN IMMEDIATE`. |

---

## 3. NFR-1 Scale & Memory Benchmark (Synthetic 100k Harness)

Per stakeholder decision, `NFR-1` verification uses a standalone **synthetic generator** (`scripts/gen_synthetic_archive.py`) rather than duplicating real personal family photos:

- **Synthetic Tree Profile (`100,000` files):**
  - 75% canonical date photos (`.jpg`, `.heic` / valid minimal JPEG bytes with synthetic EXIF tags across `2008`–`2026` folders)
  - 10% synthetic `.mov`/`.mp4` stubs (valid ISO BMFF `ftyp`/`moov` metadata headers)
  - 5% `RAW` stubs + paired `<canonical_stem>.<ext>.xmp` sidecars
  - 5% canonical `month_approx` / `year_approx` counter files (`YYYY-MM (NNNN)`)
  - 5% `legacy_unparsed` paths + 10 intentionally corrupted/unreadable files
- **Measured Metrics & Pass Thresholds (`DEC-028`):**
  1. **Initial Read-Only Index (`M1.1`):** wall time `<= 900s` (`15 min`) and peak RSS `<= 1.5 GB` (measured via `/usr/bin/time -l` / `ru_maxrss`).
  2. **Incremental Rescan (unchanged 100k + 50 new/deleted files):** wall time `<= 30s` and peak RSS `<= 1.5 GB`.
  3. **M1.2 Incremental `phash_dct64_v1` Backfill:** peak RSS `<= 1.5 GB`, zero re-computation of `original_sha256` / `pixel_hash`.
- *(In CI, a scaled 2,000-file sanity benchmark runs in `< 10s` to catch algorithmic `O(N^2)` regressions early; the full 100,000-file benchmark runs locally on Apple M1 SSD before M1.1 & M1.2 sign-off.)*

---

## 4. Milestone 1.2 Offline AI Evaluation & Threshold Calibration

### 4.1 Evaluation Dataset (`sandbox/eval_dataset/`)
Stored strictly outside Git (`sandbox/eval_dataset/labels.json` + local test media), structured into 5 labeled tracks (`~200–400` representative items total + a pure-synthetic mini sanity fixture in `tests/`):

| Track | Required Labels / Ground Truth | Minimum Sample Guidance |
| :--- | :--- | :--- |
| **A. Clutter (`Stage 3`)** | `is_clutter` (`screenshot` \| `photo_of_screen` \| `receipt` \| `document` \| `meme` \| `clean_photo`), incl. messenger `.jpg` family photos & `indoor_photo_with_tv_background` (hard negatives, Issue `#9`) | `>= 80` items (`~40%` clutter, `~60%` hard-negative family photos + background-screen interiors) |
| **B. Low Quality (`Stage 7`)** | `is_low_quality` + sub-reasons (`blur`, `exposure`, `bad_framing`), incl. night scenes (hard negatives), `RAW` `< 1024px` underexposed preview, `RAW` `>= 1024px` blurry preview (`DEC-049`) | `>= 80` items |
| **C. Global Variants (`Step 6b`)** | `variant_group_id` linking originals + resized/cropped/WhatsApp/Telegram re-encodes, plus same-event distinct-angle negative pairs | `>= 40` positive variant pairs + `>= 40` hard-negative event pairs |
| **D. Burst Series (`Step 6a/6c`)** | `burst_group_id` + human-annotated acceptable keeper set (`acceptable_keepers[]`) + partial archive-match subsets | `>= 15` burst groups (`3–8` frames each) |
| **E. `approx` Ordering (`Stage 7b`)** | `expected_bucket` (`morning`, `midday`, `sunset`, `evening`, `night`) for photos & `approx` videos | `>= 50` items across all 5 buckets |

### 4.2 Target Metrics & Calibration Protocol (`DEC-036`)

`scripts/run_evals.py` evaluates tracks A–E reproducibly and emits a JSON + Markdown report:

| Task | Mandatory Pass Target (`NFR-3` / `DEC-036`) | Diagnostic Metrics |
| :--- | :--- | :--- |
| **Clutter / Screenshots** | **`Precision >= 95.0%`**, **`Recall >= 85.0%`** | `F1`, False Positive Rate on messenger `.jpg` family photos |
| **Low-Quality (`blur`/`exposure`/`bad_framing`)** | **`Precision >= 90.0%`**, **`Recall >= 80.0%`** | Per-reason (`blur`, `exposure`, `bad_framing`) P/R; night-scene FP rate |
| **Global Variants** | **`Precision >= 95.0%`**, **`Recall >= 85.0%`** | `F1`, False Positive Rate on burst/multi-angle pairs (`< 0.90`) |
| **Burst Selection (`Step 6c`)** | Tracking benchmark (`>= 85%` `recommended_keeper ∈ acceptable_keepers[]`) | Fallback agreement rate vs VLM selection |
| **`day_approx` Buckets (`Stage 7b`)** | Tracking benchmark (`>= 80%` exact/adjacent chronological bucket accuracy) | Video keyframe extraction success rate |
| **8 GB M1 Hardware Budget (`ADR-005`)** | Peak combined `(Python + Ollama)` RSS fits inside 8 GB without OOM / swap freeze | Median latency per image (`ms/img`), VLM JSON parse failure rate (`< 1%`) |

### 4.3 Preliminary Clamp Calibration Procedure (`DEC-036`)
Before locking M1.2 defaults:
1. Run parameter sweep on Track B (`blur_laplacian_threshold` across `[30..250]`, `exposure_clip_ratio` across `[0.70..0.95]`) and Track C/D (`variant_similarity_threshold` across `[0.80..0.96]`, `burst_similarity_threshold` across `[0.82..0.97]`).
2. Select default operating points maximizing Recall while strictly clearing mandatory Precision floors (`>= 90%` / `>= 95%`), and confirm `[min, max]` clamp bounds in `Guardrails` (`TECH_SPEC.md §8.1`) still protect against false positives at both extremes (`PolicyError` boundaries).
3. Benchmark the pulled 2B–4B quantized Ollama VLM candidates — `qwen3-vl:2b` (`1.9 GB`, Apache 2.0, `vision + tools`), `qwen2.5vl:3b` (`3.2 GB`, Apache 2.0, `vision`, structured-JSON ReAct fallback), and `gemma3:4b` (`3.4 GB`, Gemma Terms of Use, `vision`, structured-JSON ReAct fallback) — on Tracks A, B, D, E using `max_edge = 768px` resize (`ADR-005`, `think=False` for thinking VLMs) and record winning model ID in `TECH_SPEC.md` before M1.2 release.

### 4.4 Observed M1.2 Benchmarks & Settled Default (`2026-12-29`, Apple Silicon M1, 8 GB RAM)

#### A. `NFR-1` 100k `index --backfill-phash` (`sandbox/nfr1_100k/`, Ollama Unloaded)
- **Cold `phash_dct64_v1` Backfill (`100,000` files: `85,002` `.jpg`, `4,999` `.dng`, `9,999` `.mp4` -> `84,992` `.jpg` pHashes populated, `10` corrupt logged):** `47.70s` engine (`48.54s` wall via `/usr/bin/time -l`), peak RSS **`839.0 MB`** (`879,738,880` bytes, target `<= 15 min` / `<= 1.5 GB`).
- **Second Unchanged Incremental Scan (`index --backfill-phash`):** `27.27s` engine (`28.49s` via direct `.venv/bin/photo-agent`, `844.9 MB` max RSS / `826.7 MB` footprint, target `<= 30s`).
- **Key Engineering Fixes Verified:** Added `-q` to persistent `exiftool -stay_open` batch reads/RAW preview extraction (`72x` speedup on 50 DNGs: `14.86s -> 0.205s`), shared a single `open_decode_pool()` across chunks, and removed `max_tasks_per_child=200` after isolating a Python `3.14.4` macOS `spawn` worker-recycle deadlock.

#### B. Head-to-Head Compact Comparison (`sandbox/eval_compact/`, Pairwise `<= 2` Burst Tournament, Ollama `0.40.16`)
| Model | Track A P / R | Track B P / R | Track C P / R | Track D Keeper | Track E Adj / Exact | Med Latency | VLM Err Rate | Verdict |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`gemma3:4b`** | `83.3% / 100.0%` | `100.0% / 83.3%` | `100.0% / 100.0%` | **`100.0%`** | **`100.0% / 80.0%`** | **`14.5s`** | **`0.0%`** | **Selected Default (`430.0s`)** |
| `qwen2.5vl:3b` | `100.0% / 100.0%` | `100.0% / 83.3%` | `100.0% / 100.0%` | `0.0%` (blur inversion) | `60.0% / 60.0%` | `22.8s` | `0.0%` | Eliminated (`Track D/E` + slow `1101` tokens/img) |
| `qwen3-vl:2b` | `100.0% / 100.0%` | `100.0% / 83.3%` | `100.0% / 100.0%` | `100.0%` *(det fallback)* | `100.0% / 80.0%` | `18.1s` | `12.5% A / 100.0% D` | Eliminated (`qwen3-vl-thinking` ignores `think=False`, empties JSON & times out) |

#### C. Full 316-Item Certification Run (`sandbox/eval_dataset/`, `gemma3:4b`)
- **Track A (`84` items, clutter + `photo_of_screen` + room-TV hard negatives):** **`97.1% Precision / 100.0% Recall`** (`F1=0.986`, `tp=34, fp=1, tn=49, fn=0`, `0.0%` TV FP, `0.0%` err rate) — **PASS (`>= 95% / >= 85%`)**
- **Track B (`86` items, blur/exposure/bad_framing/night + `DEC-049` SubIFD DNGs):** **`100.0% Precision / 84.9% Recall`** (`F1=0.918`, `tp=28, fp=0, tn=53, fn=5`, `0.0%` night FP, `0.0%` err rate) — **PASS (`>= 90% / >= 80%`)**
- **Track C (`80` pairs, variants + same-event hard negatives):** **`100.0% Precision / 100.0% Recall`** (`F1=1.000`, `40/40` TP, `0` FP) — **PASS (`>= 95% / >= 85%`)**
- **Track D (`16` burst groups, pairwise `<= 2` tournament):** **`87.5% Keeper Accuracy`** (`0.0%` err rate) — **PASS (`>= 85%`)**
- **Track E (`50` items across `morning..night` incl. `5` `.mp4` `FFmpeg` keyframes):** **`92.0% Adjacent / 82.0% Exact Accuracy`** (`100.0%` keyframe success rate, `0.0%` err rate) — **PASS (`>= 80%`)**
- **Memory, Latency & Threshold Calibration:** Peak Python RSS **`105.23 MB`** (`16.75s` median latency per `ADR-005`, `0.0%` VLM error rate across all `207` live `gemma3:4b` calls; offline eval uses `768px` Track A/B/D/E resize and `1`-frame `.mp4` keyframe baseline whereas production uses `1024px` clutter resize in `stage3_clutter.py` and up to `3` keyframes in `naming.py`). Parameter sweeps confirmed Guardrails defaults cleanly inside safe optima (`blur_laplacian_threshold=100.0` avoids sharp `110.7` negatives; `exposure_clip_ratio=0.85`; `variant_similarity_threshold=0.90`; `burst_similarity_threshold=0.92`).
