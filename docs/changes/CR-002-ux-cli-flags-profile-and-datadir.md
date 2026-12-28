# Change Request: CR-002 — User-Friendly Workspace UX (`--library`/`--incoming`, Saved Profile & Auto `data-dir`)

- **Status:** `APPROVED`
- **Date:** `2026-12-28`
- **Author:** Stakeholder / Agent (GitHub Issue `#14`, M1.1 UAT-05)
- **Target Baseline Version:** `intent_baseline.md v1.11` → `v1.12`

---

## 1. Motivation & Problem
Real-world non-developer UAT (`docs/USER_GUIDE.md`) identified three key usability barriers in M1.1's developer-centric CLI configuration:
1. **Jargon-heavy flags:** `--archive-root` (`PLA_ARCHIVE_ROOT`) suggests a backup ZIP archive rather than the user's main photo library (`--library`), and `--staging-root` (`PLA_STAGING_ROOT`) is developer terminology rather than an incoming/review workspace (`--incoming`).
2. **Silent relative `sandbox/*` defaults:** Leaving roots unconfigured silently resolves to `sandbox/archive`, `sandbox/staging`, and `sandbox/data` inside whichever directory the user's shell happens to open in.
3. **Exposed internal database path (`--data-dir` / `PLA_DATA_DIR`) & manual `~/.zshrc` exports:** End users should not need to choose an internal `library.db` folder manually or edit shell RC files; moreover, M1.2 should support running `photo-agent` globally from any directory without `cd` into the repository (with standalone macOS `.app`/pkg bundle and Homebrew tap deferred to Pre-Release / Phase 2).

---

## 2. Requested Behavior (Delta)

- **Add:**
  1. **User-Friendly Primary CLI Options & Envvars (with Backwards-Compatible Aliases):**
     - `--library PATH` (`PLA_LIBRARY`) as the primary label for `<ARCHIVE_ROOT>`, aliasing `--archive-root` (`PLA_ARCHIVE_ROOT`).
     - `--incoming PATH` (`PLA_INCOMING`) as the primary label for `<STAGING_ROOT>`, aliasing `--staging-root` (`PLA_STAGING_ROOT`).
     - `--profile PATH` (`PLA_PROFILE`) override for non-default profile path (ensuring deterministic test isolation).
  2. **Auto-Managed Hidden `data_dir`:**
     - When `--data-dir` / `PLA_DATA_DIR` / profile `data_dir` is omitted, deterministically derive a per-library internal state directory inside OS app-data:
       - If `XDG_DATA_HOME` is explicitly set (including on macOS for test isolation): `${XDG_DATA_HOME}/photo-library-agent/libraries/<slug>-<sha256_12>/`
       - Otherwise on macOS (`sys.platform == "darwin"`): `~/Library/Application Support/photo-library-agent/libraries/<slug>-<sha256_12>/`
       - Otherwise on Linux / XDG: `~/.local/share/photo-library-agent/libraries/<slug>-<sha256_12>/`
       where `<slug>` is ASCII-normalized from `resolved_library_root.name` (`[a-z0-9_-]`, fallback `"library"`, max 32 chars) and `<sha256_12>` is `sha256(str(resolved_library_root).encode("utf-8")).hexdigest()[:12]`.
     - Always pass the derived `data_dir` through `GuardrailsPolicy.validate_roots_non_overlap()` so `<DATA_ROOT>` remains strictly outside `<ARCHIVE_ROOT>` and `<STAGING_ROOT>` and non-symlinked (`DEC-005`, `ADR-001`).
     - Preserve `--data-dir` / `PLA_DATA_DIR` for advanced overrides, benchmarks, and tests.
  3. **Saved Workspace Profile & Setup Commands:**
     - Persist workspace configuration in `~/.config/photo-library-agent/profile.json` (`0o600` in `0o700` dir, `O_NOFOLLOW`, rejecting symlinks, or `${XDG_CONFIG_HOME}/photo-library-agent/profile.json` / `--profile` override) storing `library_root`, `incoming_root`, optional `data_dir`, and optional default `batch_tz`.
     - Add `photo-agent setup [--library PATH] [--incoming PATH] [--data-dir PATH] [--tz TZ] [--clear-tz] [--yes] [--json]` (expands `~` and resolves absolute paths; fails fast with `PolicyError` if `--json` omits required paths, if any target is a symlink or existing regular file, or when overwriting an existing profile / pointing `--library` at a non-existent folder without `--yes` or interactive confirmation [`AUD-CR-007` 1-A]) and `photo-agent config show [--json]` (read-only diagnostic returning exit code `0` with `configured: false` / informative status when no profile or flags are configured [`AUD-CR-007` 2-B]).
     - **Workspace-Scoped Precedence & Alias Validation (`AUD-CR-002`):**
       - Fail fast with `PolicyError` if conflicting aliases are supplied simultaneously **within the same tier** with different resolved values (`--library` vs `--archive-root` on CLI, `--incoming` vs `--staging-root` on CLI, `PLA_LIBRARY` vs `PLA_ARCHIVE_ROOT` in env, `PLA_INCOMING` vs `PLA_STAGING_ROOT` in env—checking env pairs only when no CLI flag in that pair is passed, so CLI cleanly overrides envvars).
       - Precedence per field: `CLI flags > Envvars > Saved profile > Fail fast with PolicyError (exit code 2)` (`batch_tz`: `--tz > profile.batch_tz > None` per `DEC-021`, with `setup --clear-tz` or re-running `setup` without `--tz` clearing `profile.batch_tz`).
       - **Cross-Library Isolation Invariant:** Whenever CLI/env supplies a `library_root` whose resolved path differs from `profile.library_root`, NEVER inherit `profile.data_dir` (auto-derive the new library's isolated `<slug>-<sha256_12>` `data_dir` unless `--data-dir`/`PLA_DATA_DIR` is explicitly provided), NEVER inherit `profile.batch_tz` (`batch_tz` falls back to `--tz > None`), and require explicit `--incoming` / `PLA_INCOMING` (`PolicyError` otherwise), while allowing `--incoming` override alone on the same `library_root`.
  4. **M1.1 → M1.2 Legacy `./sandbox/data/` Upgrade Note (`AUD-CR-006`):**
     - If CLI auto-derives a brand-new empty `data_dir` (`library.db` does not exist yet) while legacy `./sandbox/data/library.db` exists in CWD, emit a non-mutating stderr warning pointing users to `--data-dir ./sandbox/data` (or `setup --data-dir ...`) so M1.1 `_needs_date/` items and `folder_cursors` are never silently orphaned.
  5. **M1.2 Global CLI Install vs Pre-Release Bundle:**
     - In **M1.2**, support global `photo-agent` CLI invocation from any working directory via standard Python tool installation (`uv tool install .` / `pipx` / wheel script entry point).
     - Defer Homebrew tap (`brew install photo-library-agent`) and signed macOS standalone bundle (`.app` / `.pkg`) strictly to **Pre-Release / Phase 2** (`Issue #14` follow-up).
- **Modify:**
  - Replace unconfigured `Path("sandbox/archive")`, `Path("sandbox/staging")`, `Path("sandbox/data")` fallback defaults in `cli/app.py` with profile/env/flag resolution and fail-fast `PolicyError` when unconfigured.
- **Deprecate / Remove:**
  - Silent fallback to relative `./sandbox/*` workspace directories in CLI execution.

---

## 3. Impacted Specifications
- [x] `docs/requirements/intent_baseline.md` (`v1.11` → `v1.12`)
- [x] `docs/requirements/domain_rules.md` (`§1` workspace separation note)
- [x] `docs/requirements/prd.md` (`§3`, `§4 FR-7`)
- [x] `docs/requirements/use_cases.md` (`UC-12`, new setup/profile coverage)
- [x] `docs/requirements/decision_log.md` (`DEC-055`)
- [x] `docs/architecture/TECH_SPEC.md`, `docs/architecture/DIAGRAMS.md`, `docs/architecture/adr/ADR-001` & `ADR-003`

---

## 4. Backward Compatibility & Regression Risks
- **Domain Invariants Check:** Strictly preserves `GuardrailsPolicy` Mutual Non-Overlap Invariant, non-symlink root enforcement, `<ARCHIVE_ROOT>` isolation (`DEC-004`, `DEC-005`), and SQLite-outside-archive placement (`ADR-001`). Eliminates accidental writes into whatever current directory (`sandbox/`) a shell opened in.
- **Architecture / Code Impact:** Fully backward-compatible for scripts and existing tests passing `--archive-root`, `--staging-root`, `--data-dir`, or `PLA_ARCHIVE_ROOT`/`PLA_STAGING_ROOT`/`PLA_DATA_DIR`. Tests that run CLI commands without flags must pass `--profile` or isolated `HOME` + `XDG_CONFIG_HOME` + `XDG_DATA_HOME` or explicit flags, never touching real user `~/.config/photo-library-agent/` or OS app-data directories.

---

## 5. Audit Sign-Off
- **Audit Report:** `docs/requirements/audit_report.md`
- **Gate Verdict:** `PASS` (Stakeholder accepted `DEC-055` + `AUD-CR-002` Opt A + `AUD-CR-007` 1-A/2-B via `HITL_Queue`; final Stage 6 doc-sync gaps `AUD-001..AUD-008` resolved cleanly)
