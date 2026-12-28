# Adversarial Requirements & Change Request Audit Report (`CR-001`, `CR-002`)

**Audit Pass:** Iteration 2 of max 2 (Final CR Verification after HITL Closure `DEC-054` / `DEC-055`)  
**Audited Scope:** `CR-001`, `CR-002`, `docs/requirements/*`, `docs/architecture/{TECH_SPEC,DIAGRAMS,EVALS,adr/ADR-001,003,005}.md`, `src/photo_library_agent/` *(M1.1 codebase)*  
**Note on Isolation Scope:** Only the explicitly allowlisted paths were read; prior `audit_report.md` was not read, so verification of prior finding IDs not cited inline (`AUD-CR-002`, `AUD-CR-006`, `AUD-CR-007`) was performed directly against all `CR-001`/`CR-002` deltas, requirements, architecture specs, and M1.1 source code.

---

## 1. Audit Verdict (Gate Status): `CONDITIONAL PASS`

- **CRITICAL:** `0` — Zero irreversible media loss/overwrite risks, zero Google Photos sync or cloud privacy breaches, and zero direct L1 business-rule contradictions.
- **MAJOR:** `3` — All 3 are pure specification-synchronization / traceability / testability defects between `CR-001`/`CR-002` and `TECH_SPEC.md`/`EVALS.md` (including unpropagated `AUD-CR-006` and an internal `TECH_SPEC.md §4.2` `v1` vs `v2` DDL contradiction against `src/photo_library_agent/db/schema.py`). None require stakeholder HITL.
- **MINOR:** `5` — Non-blocking clarifications and M1.2 implementation/traceability notes.
- **UNVERIFIED_ASSUMPTION:** `0` — All stakeholder forks (`CR-1`/`DEC-054`, `CR-2`/`AUD-CR-002` Opt A, `CR-3`/`AUD-CR-007` 1-A & 2-B) are `ACCEPTED` in `decision_log.md` and `hitl_queue.md`.

---

## 2. Summary Metrics

| Severity | Count | Status |
| :--- | :---: | :--- |
| `CRITICAL` | 0 | Pass |
| `MAJOR` | 3 | Spec-sync fixes required before M1.2 coding (0 HITL) |
| `MINOR` | 5 | Recommended clarifications / M1.2 implementation notes |
| `UNVERIFIED_ASSUMPTION` | 0 | All HITL items settled (`DEC-054`, `DEC-055`) |

---

## 3. CR & Backward-Compatibility Verification Summary

- **`CR-001` (`DEC-054` `--use-mtime`):**
  - Verified intent alignment (`intent_baseline.md v1.12 §3(5)`), domain rules (`domain_rules.md §4.1(3), §4.2.1, §4.3, §5.1, §5.2.4, §6(5), §7`), `prd.md` (`FR-1, FR-4, FR-6, §6`), `use_cases.md` (`UC-07`), `DIAGRAMS.md` (`§1, §3, §4, §7`), `ADR-001`, `ADR-003`, and `EVALS.md §2.3`.
  - Verified `EXDEV` `(st_atime_ns, st_mtime_ns)` preservation (`TECH_SPEC.md §7.1`), dual raw UTC + localized `mtime` validation & OS range `PolicyError`, non-empty `value` rejection on `use_mtime`/`confirm_existing`, `DEC-045` non-overwrite of `manual_mtime`, `Step 6a` burst skip, and Stage 8 Step 3 Staged Write.
  - **M1.1 Code Compatibility:** `src/photo_library_agent/` is the completed M1.1 codebase (`db/schema.py` at `schema_version = 1` without `'manual_mtime'`). `core.py` (`index_archive`) already preserves `prev.date_source != "archive_path"`, and `NeedsDateBatch` re-entry (`planner.py`, `stage8_execute.py`) cleanly supports Staged Write once M1.2 extends `contracts.py`, `cli/app.py`, `stage4_companions.py`, `stage5_dates.py`, `tools/fs_tx.py`, and `v1 → v2` migration in `db/schema.py` — **except** `TECH_SPEC.md §4.2` prematurely lists `'manual_mtime'` inside the `v1` DDL snippet (`AUD-001`).
- **`CR-002` (`DEC-055` `--library`/`--incoming`, Profile & Auto `data_dir`):**
  - Verified HITL closures `AUD-CR-002` Option A (cross-library isolation) and `AUD-CR-007` 1-A (`setup` confirmation/`--yes` & `--json` fail-fast) / 2-B (`config show` exit `0` `configured: false`) across `CR-002`, `DEC-055`, `TECH_SPEC.md §3.3`, and `EVALS.md §2.3`.
  - Verified `XDG_DATA_HOME` macOS/Linux precedence, `0o600` in `0o700` dir + `O_NOFOLLOW` symlink checks, `GuardrailsPolicy.validate_roots_non_overlap()`, and M1.2 global CLI install (`uv tool install`/wheel) vs Pre-Release macOS bundle split.
  - **Gaps Found:** `AUD-CR-006` (legacy `./sandbox/data/library.db` upgrade warning) in `CR-002 §2(4)` was not propagated to `TECH_SPEC.md`, `EVALS.md`, `DEC-055`, or `UC-12` (`AUD-002`); `--clear-tz` in `CR-002 §2(3)` lacks a command binding (`AUD-003`); minor gaps `AUD-004`..`AUD-008` documented below.

---

## 4. Таблиця дефектів та розбіжностей

| ID | Severity | Category | Location | Issue Description | Proposed Resolution |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `AUD-001` | `MAJOR` | `Contradiction` / `Regression` | `docs/architecture/TECH_SPEC.md §4.2` (lines 217, 255–259, 313–317, 340–346) vs `src/photo_library_agent/db/schema.py` (lines 48–51, 128–131) & `ADR-001` | `TECH_SPEC.md §4.2` is titled `Authoritative SQLite DDL (schema_version = 1)` and states in its migration block that M1.2 `schema_version = 2` rebuilds `archive_items` and `staging_journal` to add `'manual_mtime'` to `CHECK (date_source IN (...))`, yet `'manual_mtime'` is already included inside the `schema_version = 1` DDL snippet itself, contradicting `src/photo_library_agent/db/schema.py` (`v1`) and the `v1 → v2` migration spec. | Remove `'manual_mtime'` from the `schema_version = 1` `CREATE TABLE` DDL block in `TECH_SPEC.md §4.2` so `v1` matches `src/photo_library_agent/db/schema.py` 1:1, and explicitly document the `v2` extended `CHECK` list inside the `schema_version = 2` migration section. |
| `AUD-002` | `MAJOR` | `Gap` | `docs/changes/CR-002-ux-cli-flags-profile-and-datadir.md §2(4)` (`AUD-CR-006`) vs `docs/architecture/TECH_SPEC.md §3.3`, `docs/architecture/EVALS.md §2.3`, `docs/requirements/decision_log.md` (`DEC-055`) | Prior audit requirement `AUD-CR-006` (emit a non-mutating stderr warning pointing to `--data-dir ./sandbox/data` / `setup --data-dir ...` when CLI auto-derives an empty `data_dir` while `./sandbox/data/library.db` exists in CWD) was added to `CR-002 §2(4)` but omitted from `TECH_SPEC.md §3.3`, `EVALS.md §2.3` (`test_m12_cr001_cr002_ux.py`), and `DEC-055`. | Propagate `AUD-CR-006` explicitly into `TECH_SPEC.md §3.3` (noting stderr-only output so `--json` stdout stays valid), `DEC-055`, `UC-12`, and `EVALS.md §2.3` (`test_m12_cr001_cr002_ux.py`). |
| `AUD-003` | `MAJOR` | `Ambiguity` / `Gap` | `docs/changes/CR-002-ux-cli-flags-profile-and-datadir.md §2(3)` (lines 35, 38) vs `docs/architecture/TECH_SPEC.md §3.3` & `DEC-055` | `CR-002 §2(3)` line 38 mentions `"with --clear-tz or re-running setup clearing optional fields"`, but `--clear-tz` is absent from the `setup` signature (line 35), `DEC-055`, and `TECH_SPEC.md §3.3` (`setup`, `ingest`, `needs-date resolve`), leaving its command placement and semantics untestable. | Either add `[--clear-tz]` explicitly to `photo-agent setup` in `CR-002 §2(3)`, `DEC-055`, and `TECH_SPEC.md §3.3` (clearing `profile.batch_tz` cleanly), or remove the orphan `--clear-tz` phrase if re-running `setup` without `--tz` already clears optional fields. |
| `AUD-004` | `MINOR` | `Edge Case` / `Ambiguity` | `docs/changes/CR-002-ux-cli-flags-profile-and-datadir.md §2(3)` ("Cross-Library Isolation Invariant"), `DEC-055`, `TECH_SPEC.md §3.3` | When CLI/env overrides `--library` to a path differing from `profile.library_root`, `CR-002` explicitly blocks inheriting `profile.data_dir` and requires `--incoming`, but does not state whether `profile.batch_tz` from the saved workspace profile is blocked or inherited for that different library. | Apply conservative workspace isolation in `CR-002 §2(3)`, `DEC-055`, and `TECH_SPEC.md §3.3`: when resolved `library_root != profile.library_root`, do NOT inherit `profile.data_dir`, `profile.incoming_root`, or `profile.batch_tz` (`batch_tz` falls back to `--tz > None` per `DEC-021`). |
| `AUD-005` | `MINOR` | `Ambiguity` | `docs/changes/CR-002-ux-cli-flags-profile-and-datadir.md §2(3)`, `docs/architecture/TECH_SPEC.md §3.3` | Naive Typer `envvar=` binding for `--archive-root` (`PLA_ARCHIVE_ROOT`) alongside `--library` (`PLA_LIBRARY`) would see both parameters non-None when `PLA_ARCHIVE_ROOT` is in env and `--library` is passed on CLI, falsely raising an alias-conflict `PolicyError` instead of honoring `CLI flags > Envvars`. | Specify in `TECH_SPEC.md §3.3` (and test in `EVALS.md §2.3`) that dual-alias conflict checks run **within each tier** (CLI-vs-CLI via Click `ParameterSource.COMMANDLINE`, and env-vs-env in `os.environ` only when no CLI flag in that pair is set). |
| `AUD-006` | `MINOR` | `Gap` | `docs/architecture/TECH_SPEC.md §3.3`, `src/photo_library_agent/cli/app.py` (lines 166–186) | `TECH_SPEC.md §3.3` omits `PLA_PROFILE` and `${XDG_CONFIG_HOME}/photo-library-agent/profile.json` from its CLI profile notes, and does not explicitly note that `main_callback` must keep root resolution lazy (preserving `no_args_is_help=True`, `config show` exit `0`, and `setup` option forwarding without early `PolicyError`). | Document `PLA_PROFILE` / `XDG_CONFIG_HOME` and lazy root resolution in `main_callback` inside `TECH_SPEC.md §3.3`, keeping profile I/O inside `config.py` so `cli/app.py` obeys `test_architecture_imports.py`. |
| `AUD-007` | `MINOR` | `Edge Case` / `Regression` | `src/photo_library_agent/pipeline/planner.py` (lines 441–445, `filter_needs_date_items`) vs `CR-001 §2(2)` | `filter_needs_date_items` (`needs-date list`) calls `datetime.fromtimestamp(st.st_mtime)` unguarded; an out-of-range OS `st_mtime` would raise an unhandled `OverflowError`/`OSError` during `needs-date list` before the user can inspect and fix it. | Note in `TECH_SPEC.md §6.5` & `EVALS.md §2.3` that M1.2 `filter_needs_date_items` catches `(OverflowError, OSError, ValueError)` on `st_mtime` and populates `candidate_hints["file_mtime"] = "out_of_range"` instead of crashing. |
| `AUD-008` | `MINOR` | `Gap` | `docs/requirements/use_cases.md` (`UC-12`) vs `CR-002 §2(3)-(4)` & `EVALS.md §2.3` | `UC-12` covers unconfigured `PolicyError`, `--library`/`--incoming` auto `data_dir`, and `--library` isolation, but lacks explicit acceptance steps for `setup` (`--yes`/confirm & `--json` fail-fast), `config show` (`configured: false` exit `0`), conflicting alias rejection, and `AUD-CR-006` legacy `./sandbox/data/library.db` warning. | Extend `UC-12` Then-clauses in `docs/requirements/use_cases.md` to mirror `CR-002 §2(3)-(4)` and `EVALS.md §2.3`. |

---

## 5. Питання до замовника (Human-in-the-Loop Queue)

*Відкритих питань до замовника немає (`0` HITL items). Усі бізнес- та UX-розвилки `CR-001`/`CR-002` затверджені (`DEC-054`, `DEC-055`, `hitl_queue.md`), а виявлені дефекти `AUD-001`..`AUD-008` є суто технічною синхронізацією специфікацій у межах Stop Rules (Iteration 2 of max 2).*
