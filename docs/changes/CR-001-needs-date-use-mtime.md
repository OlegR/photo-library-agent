# Change Request: CR-001 — Add `--use-mtime` Resolution Action in `_needs_date/`

- **Status:** `APPROVED`
- **Date:** `2026-12-28`
- **Author:** Stakeholder / Agent (GitHub Issue `#11`, M1.1 UAT-03)
- **Target Baseline Version:** `intent_baseline.md v1.10` → `v1.11`

---

## 1. Motivation & Problem
Messenger downloads, social media saves, and metadata-stripped mobile exports frequently arrive in `<STAGING_ROOT>/_inbox/` without internal EXIF/XMP timestamps or filename dates (`missing_date`, or `zero_date`), while their filesystem modification time (`mtime`) still reflects the actual capture or save timestamp.

Under `domain_rules.md §4.1(3)`, `mtime` is rightly never trusted **automatically** during `ingest`. However, once the user inspects `needs-date list` (which already surfaces `file_mtime` in `candidate_hints`) and verifies that `mtime` values look accurate for a filtered batch, M1.1 provides no batch way to confirm each file's individual `mtime` without manually running `--assign-date` file by file.

---

## 2. Requested Behavior (Delta)

- **Add:**
  1. Add a 6th mutually exclusive action to `NeedsDateActionType` and `photo-agent needs-date resolve`: **`--use-mtime`** (`action = "use_mtime"`, no value argument), scoped strictly via `NeedsDateFilter` and `DryRunPlan` preview + explicit confirmation (`DEC-014`).
  2. **Filesystem `mtime` Preservation & Extraction:**
     - Same-volume `_inbox/ → _needs_date/` transitions preserve `st_mtime_ns` natively via `os.link`; cross-volume `EXDEV` transfers (`AtomicFS._stream_copy_partial`) MUST preserve `(st_atime_ns, st_mtime_ns)` from source via `os.utime` so `mtime` stays faithful even across mounts.
     - For each selected item, read `current_path.lstat().st_mtime` (failing fast with `PolicyError` if missing/unstatable or outside Python `datetime` range) and convert that instant into target timezone (`--tz` → GPS TZ → macOS host local TZ per `DEC-021`).
  3. **Safety & Validation Guards (`domain_rules.md §4.2.1`):**
     - Validate **both** raw UTC `datetime.fromtimestamp(st_mtime, tz=UTC)` (`st_mtime == 0`, `1970-01-01`, `1904-01-01`) **and** localized `mtime` against `1970-01-01` / `1904-01-01` (`epoch_reset` → reject with `PolicyError`), `future_date` (`> now + 24h` → reject with `PolicyError`), and `pre_1995` (`< 1995-01-01` → reject with `PolicyError` unless `--confirm-pre-1995` is set). Exempt `1980-01-01` and `2000-01-01` when explicitly confirmed via `--use-mtime`, matching `--assign-date`.
  4. **Provenance, Stage 8 Write-Back & Re-Entry (`DEC-023`, `DEC-053`):**
     - Record `date_precision = "exact"`, `date_source = "manual_mtime"`, and `requires_staged_write = True`.
     - Reject any non-empty `value` passed programmatically to `NeedsDateResolution(action="use_mtime" | "confirm_existing")` (`PolicyError`).
     - Stage 8 Step 3 writes the resolved `mtime` timestamp losslessly into EXIF/QuickTime/XMP (self-contained photos/videos, with `.png`/`.3gp` `DEC-030` `.xmp` fallback) or `.tmp_staging/*.xmp` sidecars (`RAW` and `.avi`/`.mpg`/`.mpeg` with explicit TZ offset per `DEC-043`/`DEC-048`, never mutating those media binaries).
     - In Stage 4 (`DEC-045` inheritance), never overwrite `date_source = "manual_mtime"` (or any `manual_*` resolution) with paired `RAW` EXIF during `NeedsDateBatch` re-entry.
     - Items resolved with `date_source = "manual_mtime"` re-enter `Stage 2 → 3 → 4 → 5a → 6b → 7 → 7b → 8` (`DEC-053`), explicitly skipping `Step 6a` intra-batch burst clustering because filesystem `mtime` reflects save/download time rather than camera shutter cadence (true duplicates/re-saves remain handled by `Stage 2` and `Step 6b`).
- **Modify:**
  - Extend `DateSource` literal and SQLite `CHECK (date_source IN (...))` constraints in `archive_items` and `staging_journal` (via forward-only M1.2 `schema_version = 2` migration) to include `'manual_mtime'`.
  - Allow `photo-agent needs-date resolve` mutual-exclusivity check to accept `--use-mtime` alongside the existing 5 actions.
- **Deprecate / Remove:** None.

---

## 3. Impacted Specifications
- [x] `docs/requirements/intent_baseline.md` (`v1.10` → `v1.11`)
- [x] `docs/requirements/domain_rules.md` (`§4.1`, `§4.2.1`, `§4.3`, `§5.2.4`)
- [x] `docs/requirements/prd.md` (`§4 FR-1`, `FR-6`)
- [x] `docs/requirements/use_cases.md` (`UC-07` / `UC-09`)
- [x] `docs/requirements/decision_log.md` (`DEC-054`)
- [x] `docs/architecture/TECH_SPEC.md`, `docs/architecture/DIAGRAMS.md`, `docs/architecture/EVALS.md`

---

## 4. Backward Compatibility & Regression Risks
- **Domain Invariants Check:** Does NOT trust `mtime` automatically during `ingest` (`§4.1(3)` preserved); preserves `DryRunPlan` + confirmation (`DEC-014`), non-overwriting atomic moves (`DEC-037`), read-only `<ARCHIVE_ROOT>` (`DEC-004`), and non-mutation of `RAW`/`.avi`/`.mpg`/`.mpeg` (`DEC-008`, `DEC-048`).
- **Architecture / Code Impact:** Adds `manual_mtime` to `contracts.DateSource`, `"use_mtime"` to `contracts.NeedsDateActionType`, and `--use-mtime` to `cli/app.py` + `stage5_dates.py`. Because M1.2 already introduces `schema_version = 2` (`preference_memory`), extending `archive_items` and `staging_journal` `CHECK (date_source IN (...))` cleanly inside the single atomic `v1 → v2` migration avoids any extra schema version bump and handles M1.1 databases seamlessly.

---

## 5. Audit Sign-Off
- **Audit Report:** `docs/requirements/audit_report.md`
- **Gate Verdict:** `PASS` (Stakeholder accepted `DEC-054` via `HITL_Queue` `CR-1`; `AUD-001`/`AUD-007` doc-sync gaps resolved cleanly)
