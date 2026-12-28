# ADR-003: Layered Core API, Typer CLI & Deterministic Guardrails Boundary

- **Status:** `ACCEPTED`
- **Date:** `2026-12-17`
- **Deciders:** Stakeholder + Architecture Phase
- **Related Specs:** [intent_baseline.md §2](../../requirements/intent_baseline.md#2-core-user-constraints--architectural-expectations-v10), [prd.md §3, §4 FR-7](../../requirements/prd.md), [domain_rules.md §7](../../requirements/domain_rules.md#7-execution-atomicity-non-overwriting-moves-guardrails--crash-recovery), `DEC-002`, `DEC-013`, `DEC-014`, `DEC-032`, `DEC-034`, `DEC-042`, `DEC-050`

---

## 1. Context

`DEC-002` mandates strict separation across:
`UI (CLI / Headless Core API) → Agent / Executor (M1.2) → Guardrails / Permissions → Tools Facade / Sandbox → Local LLM/VLM (M1.2)`

Key architectural constraints:
- **M1.1** must ship production-ready **without** requiring an LLM/VLM or Agent loop (`DEC-013`, `DEC-017`), exposing typed Headless Core API contracts (`IndexStats`, `DryRunPlan`, `NeedsDateBatch`, `ExecutionResult`, `ProgressEvent`) and a clean CLI.
- **M1.2** introduces the natural-language `Agent/Executor` loop and `Episodic Preference Memory`, which MUST go through the exact same `Guardrails` and `Core API` (`DryRunPlan` + `plan_token` + confirmation-gated `set_preference`/`reset_preference`) and MUST have **zero delete tools** (`DEC-003`, `DEC-032`, `DEC-044`, `DEC-050`).
- Future Phase 2+ GUI (`Local Web UI` or native app) must plug into the Headless Core API without rewriting domain/safety logic.

---

## 2. Decision

1. **Typed Headless Core API (`PhotoLibraryCore`) + Pydantic v2 Contracts (`contracts.py`):**
   - Define `PhotoLibraryCore` as a pure Python facade returning immutable **Pydantic v2** DTOs (`frozen=True` where appropriate) for `IndexStats`, `DryRunPlan`, `NeedsDateBatch`, `ExecutionResult`, and `ProgressEvent` in M1.1 (adding `PreferenceSnapshot` & `PendingPreferenceChange` in M1.2 — zero premature M1.2 stubs in M1.1).
   - CLI (`typer` + `rich`) and M1.2 `Agent/Executor` both depend strictly on `PhotoLibraryCore` and `GuardrailsPolicy`—never touching `os`, `shutil`, `sqlite3`, or `exiftool` directly.
2. **Unified `GuardrailsPolicy` Layer (`src/photo_library_agent/guardrails/policy.py`):**
   - Consolidate root non-overlap validation, `<STAGING_ROOT>/.agent.lock` (`flock`), `DryRunPlan` `StalenessGuard` (`TTL = 24h` + `source_scope`), and (in M1.2) `Preference Memory` clamps + loopback VLM URL checks inside one cohesive `GuardrailsPolicy` module raising `PolicyError`:
     - **Startup Path Guard:** Resolves symlinks (`Path.resolve(strict=False)`), enforces Mutual Non-Overlap Invariant (`<ARCHIVE_ROOT>` and `<STAGING_ROOT>` cannot be equal or nested), and enforces `<DATA_ROOT>` outside `<ARCHIVE_ROOT>`.
     - **Scoped Capability Proxy & Zero-Delete Tools:** `ReadOnlyArchiveFS` exposes strictly read-only operations inside `<ARCHIVE_ROOT>`; `StagingTxManager` & `CrashReconcileService` are the ONLY components invoking `AtomicFS` (`os.link`/`os.unlink`/`os.makedirs`, never overwriting per `DEC-037`, plus `DEC-044` post-batch OS junk/empty `_inbox/` subdir cleanup).
     - **M1.2 Preference Memory Clamps (`DEC-036`, `DEC-042`, `DEC-050`):** Enforces `CLAMP_BOUNDS` synchronously on write (`PolicyError`) + defensive clamp on DB read, and gates Agent mutations (`set_preference`/`reset_preference`) behind explicit user confirmation (`PendingPreferenceChange`).
3. **CLI Framework — `Typer` (`rich` output + `--json` mode):**
   - M1.1 implements `index`, `ingest`, `apply`, `needs-date list/resolve`, and `reconcile`; M1.2 adds `setup`, `config show`, primary `--library`/`--incoming` flags (retaining `--archive-root`/`--staging-root` aliases) + auto-derived OS app-data `<DATA_ROOT>` + fail-fast `PolicyError` when unconfigured (`CR-002` / `DEC-055`), `--use-mtime` (`CR-001`), `prefs show/set/reset`, and `chat`. Supports `--json` machine-readable output across all commands.

---

## 3. Options Considered

| Area | Selected | Alternative | Reason Rejected |
| :--- | :--- | :--- | :--- |
| **Core Contracts** | `Pydantic v2` models | Plain `dataclasses` / `TypedDict` | Pydantic gives automatic runtime schema validation, JSON serialization for `dry_run_plans.plan_payload_json` & `rollback_snapshot`, and clean JSON-Schema generation for M1.2 LLM tool calls. |
| **CLI Framework** | `Typer` + `Rich` | `argparse` / raw `click` | `argparse` becomes verbose for nested `needs-date` / `prefs` subcommands; `Typer` builds on `Click` with native type hints and fast testing via `CliRunner`. |
| **Guardrails Enforcement** | Separate `guardrails/` + capability-restricted adapters | `if/else` flags inside pipeline | Dedicated boundary prevents Agent or future UI code from bypassing read-only `<ARCHIVE_ROOT>`, `Dry-Run` staleness, or `PolicyError` clamps even by mistake. |

---

## 4. Consequences

- **High Testability:** Every `Guardrails` rule (`non-overlap`, `PolicyError` out-of-range clamp, `plan_token` expiration/drift, `read-only archive` enforcement, `zero LLM delete tools`) can be unit-tested cleanly without running the full CLI or VLM.
- **Strict Import Graph (Enforced in Code Reviews & Tests):**
  `cli` / `agent` → `core` → `guardrails` → `pipeline` → `tools` (`fs_tx` / `exiftool_adapter` / `vlm_provider`) & `db` (`LibraryDB`).
  `agent` and `cli` may NEVER import `db`, `tools.fs_tx`, `tools.exiftool_adapter`, or `sqlite3` directly.
