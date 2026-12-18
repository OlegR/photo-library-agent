# Architecture Verification Report (`docs/architecture/` — Unified Final Gate)

**Audit Date:** `2026-12-17` .. `2026-12-18`  
**Scope:** Two-Stage Bounded Architecture Verification (`GEMINI.md §3–4`) over `TECH_SPEC.md`, `DIAGRAMS.md`, `ADR-001`..`ADR-005`, `EVALS.md`, `.gitignore`, and `.github/pull_request_template.md` against baselined L1 specs (`intent_baseline.md` `v1.10`, `domain_rules.md`, `prd.md` `v1.0`, `use_cases.md`, `decision_log.md` `DEC-001`..`DEC-053`).

---

## 1. Unified Gate Verdict: **`BASELINED / READY FOR MILESTONE 1.1`**

- **Part A (`architecture-auditor`, Rounds 1–2):** Converged to **`0 CRITICAL`**, **`0 HITL Questions`**, with all 13 Round-1 findings (`ARCH-001`..`ARCH-013`) and all 7 Round-2 findings (`ARCH-014`..`ARCH-020`) resolved cleanly across `TECH_SPEC.md`, `DIAGRAMS.md`, `ADR-001..005`, `EVALS.md`, and `.gitignore`.
- **Part B (`simplicity-reviewer`, 1 Read-Only Pass):** Returned **`SIMPLIFY_RECOMMENDED`** with **`5` safe YAGNI simplifications (`SIMP-001`..`SIMP-005`, all applied)** and **`3` critical safety keepers (`KEEP-001`..`KEEP-003`, retained intact)**—preserving 100% of `DEC-001`..`DEC-053`, `Crash-Reconcile First`, `Guardrails`, and the `8 GB RAM` budget without requiring another audit loop.

---

## 2. Part A: Safety & Consistency Audit (`architecture-auditor`)

### Summary Metrics

| Round | Verdict | CRITICAL | MAJOR | MINOR | L1_DRIFT | HITL | Disposition |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **Round 1** | `FAIL` | 4 | 5 | 4 | 2 | 0 | All 13 (`ARCH-001`..`ARCH-013`) resolved before Round 2 |
| **Round 2** | `CONDITIONAL PASS` | **0** | 4 | 3 | 1 | **0** | All 7 (`ARCH-014`..`ARCH-020`) resolved before Part B |

### Round 1 Resolved Findings (`ARCH-001`..`ARCH-013`)
- **`ARCH-001` (`CRITICAL`):** Split `staging_journal.xmp_sha256` into `original_xmp_sha256` and `post_edit_xmp_sha256` (`AUD-002` recovery).
- **`ARCH-002` (`CRITICAL`):** Added `media_target_placed` + orphan `target_path` unlink when `xmp_target_path` hits `DEC-037` `FileExistsError`.
- **`ARCH-003` (`CRITICAL`, `L1_DRIFT`):** Removed non-loopback `VLM_BASE_URL` override in `ADR-005 §4`; enforced unconditional `ipaddress.is_loopback` + `follow_redirects=False`.
- **`ARCH-004` (`CRITICAL`):** Canonicalized absolute POSIX paths and blocked `\n`/`\r`/`\0` on `ExifTool -@ -` + `--` prefix on `FFmpeg`/`FFprobe`.
- **`ARCH-005`..`ARCH-013` (`MAJOR` / `MINOR`):** Added `exif_completeness_score`/`file_size` to DDL, expanded `ADR-004` 100k projection (`format_ext`, `resolved_timestamp`) with `chunk_size <= 32`, `MAX_IMAGE_PIXELS = 100_000_000` + `max_tasks_per_child=200`, single shared VLM model, APFS `NFC().casefold()` collision handling, `DIAGRAMS.md` alignment, `EVALS.md §2.3` M1.2 deterministic tests, and `.gitignore` WAL/temp patterns.

### Round 2 Resolved Findings (`ARCH-014`..`ARCH-020`)

| ID | Severity | Category | Summary & Applied Fix |
| :--- | :---: | :--- | :--- |
| **`ARCH-014`** | `MAJOR` | `L1 Drift` | `archive_items.xmp_sha256` set strictly `NULL` when `.xmp` moves to `_review/unsupported/`, populated only when `xmp_target_path` resides in `<ARCHIVE_ROOT>`. |
| **`ARCH-015`** | `MAJOR` | `Atomicity/Crash` | `Crash-Reconcile Step 1` explicitly preserves valid already-placed `target_path` (crash between media and `.xmp` move) and commits cleanly when both targets verify. |
| **`ARCH-016`** | `MAJOR` | `Atomicity/Crash` | Reset `media_target_placed = 0` on `DEC-037` `FileExistsError` at `target_path` + `(st_dev, st_ino)` verification before orphan unlink. |
| **`ARCH-017`** | `MAJOR` | `Inconsistency` | Added M1.2 lazy `phash_dct64_v1` backfill for M1.1 `NEEDS_DATE` rows, `xmp_source_path` copy + temp cleanup on `DEC-030`, and M1.1 `_inbox/`↔`_needs_date/` `RAW+JPEG` pairing. |
| **`ARCH-018`** | `MINOR` | `Scale/Memory` | Forced `unload_model()` (`keep_alive: "0"`) prior to `index_archive` and `Stage 1–2` in `ADR-005` & `TECH_SPEC.md §1.1`. |
| **`ARCH-019`** | `MINOR` | `Inconsistency` | Aligned `DIAGRAMS.md §3` (`MagicBytesInspector`, `VideoAdapter`, `unload_model`), `archive_items` upsert, `photo-agent apply`, and `RAW` `web_export_chaos`. |
| **`ARCH-020`** | `MINOR` | `Testability` | Added assertions for `ARCH-014`..`ARCH-017` edge cases in `EVALS.md §2.1–§2.2`. |

---

## 3. Part B: Simplicity & YAGNI Review (`simplicity-reviewer` — 1 Pass)

**Simplicity Verdict:** `SIMPLIFY_RECOMMENDED` → **All 5 simplifications applied safely; 3 critical mechanisms retained.**

| ID | Tag | Target | Simplification Applied / Retained | Disposition |
| :--- | :--- | :--- | :--- | :---: |
| **`SIMP-001`** | `DEFER_IMPLEMENTATION` | `TECH_SPEC §1.2, §2.2, §3.1, §3.3, §4.2, §9.2`, `ADR-001`, `ADR-002`, `ADR-003`, `EVALS §1.1, §2.1, §2.3` | Keep nullable `perceptual_hash` columns in `schema_version = 1` (`v1` creates 5 M1.1 tables only); defer `preference_memory` (`schema_version = 2` forward migration), `prefs`/`chat` CLI, `agent/`, `vlm_provider.py`, `video_adapter.py`, `stage6`/`stage7`, `run_evals.py`, `ffmpeg` CI install, and M1.2 preference/VLM unit tests strictly to **M1.2**. | **APPLIED** |
| **`SIMP-002`** | `SAFE_TO_SIMPLIFY` | `TECH_SPEC §2.2`, `DIAGRAMS §2, §3`, `ADR-001`, `ADR-003` | Collapse 5 repository classes into one `LibraryDB` store (`db/store.py` + `transaction()`), unify `GuardrailsPolicy` in `guardrails/policy.py`, and remove `PipelineOrchestrator` proxy (`PhotoLibraryCore` calls `pipeline/planner.py` directly). | **APPLIED** |
| **`SIMP-003`** | `SAFE_TO_SIMPLIFY` | `TECH_SPEC §5.1`, `ADR-002 §2.2` | Simplify `magic_bytes.py` to a ~60-line pure-Python 4 KB header prefilter + `defusedxml`, delegating deep TIFF/RAW (`FileTypeExtension`/`DNGVersion`) and structural container integrity to already-mandatory `ExifToolBatchAdapter` and `Pillow`/`pillow-heif`. | **APPLIED** |
| **`SIMP-004`** | `SAFE_TO_SIMPLIFY` | `TECH_SPEC §5.2`, `ADR-002 §2.1`, `DIAGRAMS §2, §3` | Run **one** persistent `exiftool -stay_open True` process (chunked 50–100 paths + single-file fallback), keeping `ProcessPoolExecutor(<= 4, max_tasks_per_child=200)` strictly for `Pillow`/`pillow-heif` decoding; scale `ExifTool` > 1 only if 100k benchmarks require it. | **APPLIED** |
| **`SIMP-005`** | `SAFE_TO_SIMPLIFY` | `ADR-004 §2.2`, `ADR-005 §2.1`, `DIAGRAMS §3` | Unified `LocalModelProvider` interface name across `ADR-005` & `DIAGRAMS.md` and stripped draft deliberation prose from `ADR-004 §2.2`. | **APPLIED** |
| **`KEEP-001`** | `KEEP_ESSENTIAL` | `TECH_SPEC §4.2, §7.3, §7.4` | `Crash-Reconcile First`, `PLANNED` Step 0, `media_target_placed`, `rollback_snapshot`, `AUD-002`, `AUD-003`. | **RETAINED** |
| **`KEEP-002`** | `KEEP_ESSENTIAL` | `TECH_SPEC §3.1, §3.2, §7.1, §7.2`, `ADR-003` | `PhotoLibraryCore` facade, `ReadOnlyArchiveFS`, Pydantic v2 DTOs, `StalenessGuard`, `flock`. | **RETAINED** |
| **`KEEP-003`** | `KEEP_ESSENTIAL` | `TECH_SPEC §5.3`, `ADR-002 §2.3`, `EVALS §3` | Offline `timezonefinder`, `max_tasks_per_child=200` for `libheif`, synthetic 100k benchmark generator. | **RETAINED** |

---

## 4. HITL Queue
**Open HITL Questions:** `0` — Zero unresolved business/UX forks remain. All technical and simplicity refinements align 100% with `DEC-001`..`DEC-053` and `GEMINI.md §3–4`.
