# Technical Specification (`TECH_SPEC.md`): Photo Library Organizer Agent

**Status:** `v1.1 (Phase 2 Architecture + M1.2 CR-001/CR-002 Sync)`  
**Target Platform:** macOS Apple Silicon (`arm64`, 8 GB Unified Memory baseline), Python `>= 3.12` (`uv`), `ExifTool` (`>= 13.59`), `FFmpeg`/`FFprobe` (M1.2), Local `Ollama` (M1.2)  
**Authoritative Upstream Specs:** [intent_baseline.md](../requirements/intent_baseline.md) (`v1.12`), [domain_rules.md](../requirements/domain_rules.md), [prd.md](../requirements/prd.md) (`v1.0`), [use_cases.md](../requirements/use_cases.md), [decision_log.md](../requirements/decision_log.md) (`DEC-001`..`DEC-055`), [CR-001](../changes/CR-001-needs-date-use-mtime.md), [CR-002](../changes/CR-002-ux-cli-flags-profile-and-datadir.md)  
**Architecture Decisions:** [ADR-001](adr/ADR-001-sqlite-library-index-and-journal.md) .. [ADR-005](adr/ADR-005-local-vlm-provider-8gb-apple-silicon.md)

---

## 1. System Overview, Hardware Constraints & Milestone Scope

### 1.1 Hardware & Runtime Baseline
- **Primary Workstation:** Apple M1 (`arm64`), **8 GB Unified Memory**, macOS (`APFS`), local SSD.
- **Memory Budget Invariant:**
  - `M1.1` / Indexing processes MUST stay `<= 1.5 GB` peak RSS (`NFR-1`) via streaming hashing, bounded decoding pools (`<= 4` workers with `max_tasks_per_child=200`, immediate `img.close()`), and SQLite cache caps (`~32 MB`).
  - `M1.2` Local VLM/LLM inference runs strictly sequentially via unconditional loopback `Ollama` (`ADR-005`) using **one shared 2B–4B Q4 multimodal model** (`~2.0–3.2 GB`) behind the single `LocalModelProvider` interface for both `AgentExecutor` and vision stages (never holding two separate models resident simultaneously). `AgentExecutor` / `PhotoLibraryCore` MUST call `unload_model()` (`keep_alive: "0"`) before `index_archive` and `Stage 1–2` (and after planning completes) so `Ollama` stays at `0 MB` during indexing and macOS + Python + VLM fit cleanly inside 8 GB RAM without swap thrashing.
- **Python Compatibility Policy:** `pyproject.toml` declares `requires-python = ">=3.12"`. At Milestone 1.1 bootstrap (`uv sync`), verify prebuilt `arm64` binary wheels (`pillow-heif`, `rawpy`, `numpy`, `pydantic`) on Python `3.14`; if any C-extension wheel lags `3.14`, pin the virtual environment to `3.12` (`uv python pin 3.12`).

### 1.2 Milestone Capability Split (`M1.1` vs `M1.2`)

| Component / Pipeline Stage | Milestone 1.1 (Deterministic Production XnView Replacement) | Milestone 1.2 (Local AI Curation, Agent & Memory) |
| :--- | :--- | :--- |
| **Core API & CLI** | M1.1 `PhotoLibraryCore` + `typer` CLI (`index`, `ingest`, `apply`, `needs-date`, `reconcile`) | Adds `setup`/`config show`, `--library`/`--incoming` + aliases, auto `data_dir`, `--use-mtime`, `get/propose/commit_preference_change`, `prefs show/set/reset`, `chat` Agent loop |
| **SQLite Schema** | `schema_version = 1`: 5 M1.1 tables (`perceptual_hash` columns kept `NULL` for zero-rewrite backfill) | Forward migration `schema_version = 2` adds `preference_memory`, extends `date_source` CHECK with `'manual_mtime'`, + populates `perceptual_hash` |
| **Stage 1: Hygiene & `.xmp`** | Full magic-bytes check (`DEC-046`), `.xmp` binding (`DEC-029`), OS junk queue (`DEC-044`) | Unchanged |
| **Stage 2 / 5a: Dedup** | `byte_exact` (SHA-256) & `pixel_hash_v1` across `<ARCHIVE_ROOT>`, `_inbox/`, `_needs_date/` | Adds incremental `phash_dct64_v1` backfill on `archive_items` & M1.1 `NEEDS_DATE` rows (`UC-10`) |
| **Stage 3: Clutter** | Deterministic OS tags/prefixes & mobile+desktop `.png` screen dimensions + companion cascade | Adds VLM clutter classification (screenshots, `photo_of_screen` `#9`, receipts, docs, memes) |
| **Stage 4: Companions** | Live `.mov` (`ContentIdentifier`) + same-folder/same-stem `RAW+JPEG/HEIC` + `DEC-045` date inheritance | Adds cross-folder & `<ARCHIVE_ROOT>` `RAW+JPEG` matching via `phash_dct64_v1`; preserves `DEC-051` exemption |
| **Stage 5 / `_needs_date/`** | Full timestamp resolution, Tier 1 & Tier 2 checks, `assign_date`/`approx`/`clock_shift`/`tz_retag`/`confirm_existing` | Adds `--use-mtime` (`use_mtime`, `CR-001`) + `VLM` visual hints surfaced in `NeedsDateBatch` |
| **Stage 5b / 6: Variants & Bursts** | Inactive (`DEC-017` `ACCEPTED_RISK`) | Active: `Step 6a` bursts → `Step 6b` global variants → `Step 6c` VLM + fallback keeper |
| **Stage 7: Quality** | Inactive | Active: `blur`, `exposure`, VLM `bad_framing` (`>= 1024px` guard on standalone `RAW` per `DEC-049`) |
| **Stage 7b: `approx` Ordering** | Deterministic M1.1 sort chain (`m1_default` bucket `[13:00:00..23:59:59]`) + `folder_cursors` | Adds VLM `DEC-022` time-of-day buckets + `ffmpeg` video keyframes (`midday` fallback) |
| **Stage 8 & Crash-Reconcile** | Full crash-safe staged writes, `DryRunPlan` staleness guard, `DEC-030`/`DEC-037`/`AUD-002`/`AUD-003` | Unchanged |

---

## 2. Layered System Architecture & Module Layout

### 2.1 Dependency Rule (`DEC-002`, `ADR-003`)

```text
  ┌─────────────────────────────────────────────────────────────────────┐
  │ UI Layer: cli/ (Typer + Rich)  │  (Future Phase 2+ Local Web UI)    │
  └────────────────────────┬───────────────────────┬────────────────────┘
                           │                       │
                           ▼                       ▼
  ┌─────────────────────────────────┐   ┌───────────────────────────────┐
  │ agent/ (M1.2 ReAct Executor)    │──▶│ core/ (PhotoLibraryCore API)  │
  └────────────────────────┬────────┘   └──────────────┬────────────────┘
                           │                           │
                           ▼                           ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ guardrails/ (Sandbox Paths, Root Non-Overlap, Plan Token, Clamps)   │
  └──────────────────────────────────┬──────────────────────────────────┘
                                     │
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ pipeline/ (Stages 1–8, Anomaly Detector, Naming, Crash-Reconcile)   │
  └──────────────────────────────────┬──────────────────────────────────┘
                                     │
                                     ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ Tools Facade: db/ (LibraryDB), ExifToolBatch, MediaDecoder,         │
  │   MagicBytes, FilesystemTx, [M1.2: VideoAdapter, LocalModelProvider]│
  └─────────────────────────────────────────────────────────────────────┘
```

**Import Invariants (Verified by Unit Architecture Test):**
1. `cli/` (and M1.2 `agent/`) MUST NOT import `sqlite3`, `os.unlink`, `os.replace`, `subprocess`, `tools.fs_tx`, `tools.exiftool_adapter`, `tools.media_decoder`, or `db/*` directly; all media, index, and preference actions pass exclusively through `PhotoLibraryCore` and `GuardrailsPolicy` (while M1.2 `agent/` uses only the injected `LocalModelProvider` interface for local LLM ReAct reasoning).
2. `ReadOnlyArchiveFS` exposes zero write/move/unlink methods; `<ARCHIVE_ROOT>` mutations occur strictly through `StagingTxManager` / `CrashReconcileService` via non-overwriting `os.link` / `.__agent_<uuid>.partial` copy.
3. M1.2 `agent/` tool registry contains **zero** filesystem deletion tools (`DEC-003`, `DEC-044`).

### 2.2 Repository Layout (`M1.1` builds core only; `[M1.2]` modules added in Milestone 1.2)

```text
photo-library-agent/
├── pyproject.toml                     # uv project config, requires-python >= 3.12, ruff, mypy, pytest
├── uv.lock
├── .github/workflows/
│   ├── privacy-guard.yml              # Active PR/push CI: gitleaks full-history + scripts/privacy_check.py
│   ├── ci.yml                         # Fast PR/push gate: ubuntu-latest (exiftool + ffmpeg + ext4 casefold APFS-parity)
│   └── macos-ci.yml                   # Non-blocking macos-15 check (workflow_dispatch + nightly schedule + release tags)
├── .githooks/
│   ├── pre-commit                     # Local hook: scripts/privacy_check.py --staged
│   └── pre-push                       # Local hook: full scripts/privacy_check.py (+ local gitleaks if installed)
├── docs/
│   ├── requirements/                  # Baselined Phase 1 specs (intent, domain_rules, prd, use_cases, decision_log)
│   └── architecture/                  # TECH_SPEC.md, DIAGRAMS.md, adr/ADR-001..005.md, EVALS.md, audit_report.md
├── src/photo_library_agent/
│   ├── __init__.py
│   ├── config.py                      # RuntimeConfig (incl. PLA_VLM_URL/PLA_VLM_MODEL/PLA_VLM_ENABLED/vlm_timeout_sec) + CR-002 profile/auto data_dir resolution (no sandbox/* default)
│   ├── contracts.py                   # Pydantic v2 DTOs (IndexStats, DryRunPlan, NeedsDateBatch, ExecutionResult...)
│   ├── core.py                        # PhotoLibraryCore facade + ProgressEvent emitter (calls planner directly)
│   ├── errors.py                      # Shared exception hierarchy (PolicyError, LockBusyError, PlanStaleError, ConflictAbortError, ExternalToolError, VolumeIOError)
│   ├── guardrails/
│   │   ├── __init__.py                # Guardrails package exports
│   │   └── policy.py                  # Unified GuardrailsPolicy (PathSandbox, flock, StalenessGuard, preference clamps, loopback URL guard)
│   ├── db/
│   │   ├── schema.py                  # Forward-only SQL migrations (v1 M1.1 5 tables; [M1.2 v2 preference_memory])
│   │   └── store.py                   # Unified LibraryDB store + transaction() (BEGIN IMMEDIATE)
│   ├── pipeline/
│   │   ├── planner.py                 # plan_inbox / plan_reentry entrypoints (Stages 1–7b)
│   │   ├── stage1_hygiene.py          # 4 KB magic-bytes prefilter, XMP binding, OS junk, staging naming
│   │   ├── stage2_dedup.py            # Streaming SHA-256, pixel_hash_v1, EXIF completeness score
│   │   ├── stage3_clutter.py          # M1.1 screenshot tags/dims + cascade (+ [M1.2] VLM hook)
│   │   ├── stage4_companions.py       # Live .mov, RAW+JPEG/HEIC, DEC-045 inheritance (+ [M1.2] cross-folder)
│   │   ├── stage5_dates.py            # Extraction, Tier 1/2 anomaly detection, NeedsDate actions
│   │   ├── stage6_variants_bursts.py  # [M1.2 only] Step 6a bursts, Step 6b variants, Step 6c selection
│   │   ├── stage7_quality.py          # [M1.2 only] blur, exposure, bad_framing
│   │   ├── naming.py                  # Final naming, _01 collisions, day_approx & month/year folder_cursors
│   │   ├── stage8_execute.py          # StagingTxManager: DryRunPlan execute, DEC-030 fallback, error isolation
│   │   └── crash_reconcile.py         # Crash-Reconcile First Steps 0–3
│   ├── tools/
│   │   ├── _proc.py                   # Bounded subprocess runner (shell=False, streaming caps, explicit timeouts)
│   │   ├── magic_bytes.py             # Pure-Python 4 KB header prefilter + defusedxml (10 MB XMP cap + deep TIFF/MOV check)
│   │   ├── exiftool_adapter.py        # Single persistent -stay_open True process + error classifier
│   │   ├── media_decoder.py           # Pillow + pillow-heif + RAW preview + [M1.2] phash_dct64_v1 & Laplacian
│   │   ├── fs_tx.py                   # ReadOnlyArchiveFS, AtomicFS (os.link/unlink, copy_to_staged, .__agent_uuid.partial)
│   │   ├── video_adapter.py           # [M1.2 only] ffprobe/ffmpeg keyframe extraction
│   │   └── vlm_provider.py            # [M1.2 only] LocalModelProvider protocol + loopback Ollama adapter
│   ├── agent/                         # [M1.2 only] ReAct AgentExecutor (__init__.py, tools.py, executor.py) + confirmation-gated preference tools
│   └── cli/
│       └── app.py                     # Typer CLI commands (--library/--incoming + aliases, setup, config show, M1.2 prefs/chat) & Rich formatters (imports core/contracts/config/errors only)
├── scripts/
│   ├── privacy_check.py               # Public-repo guard (media/DB/env/.DS_Store/secrets/PII check)
│   ├── gen_synthetic_archive.py       # NFR-1 synthetic 100k tree generator (for EVALS.md benchmark)
│   └── run_evals.py                   # [M1.2 only] offline eval harness (Precision/Recall/F1 + RSS)
├── tests/
│   ├── unit/                          # Pure logic: magic bytes, dates, Tier 1/2, buckets, guardrails, state machine
│   ├── integration/                   # Real exiftool + SQLite + fs crash injection in tmp_path
│   └── fixtures/                      # Code-only synthetic factory helpers (ZERO personal media binaries!)
└── sandbox/                           # Gitignored local manual sandbox (archive/, staging/, data/, eval_dataset/)
```

---

## 3. Core API Contracts & CLI Specification

### 3.1 `PhotoLibraryCore` Typed Interface (`src/photo_library_agent/core.py`)

All methods accept an optional `on_progress: Callable[[ProgressEvent], None] | None = None` callback and enforce `Crash-Reconcile First` before scanning/planning/indexing. Unless noted as `[M1.2]`, signatures below represent the exact M1.1 contract (`SIMP-001` — zero M1.2 stubs in M1.1). `execute_plan()` returns `ExecutionResult` on `COMPLETED` or `PARTIAL_ERROR_ISOLATED`, and raises `PlanStaleError` / `ConflictAbortError` / `VolumeIOError` on aborts.

- `reconcile(on_progress=None) -> ReconcileReport` — Acquires `.agent.lock`, runs `Crash-Reconcile` Steps 0–3, releases lock.
- `index_archive(on_progress=None) -> IndexStats` (M1.1; `[M1.2]` adds `backfill_phash: bool = False`) — Runs `Crash-Reconcile First` (and `[M1.2]` unloads any active Ollama model via `keep_alive: "0"`), acquires `.agent.lock`, executes incremental read-only `<ARCHIVE_ROOT>` scan (`UC-10`), updates `folder_cursors` & `index_version`, and when `[M1.2] backfill_phash=True` populates `phash_dct64_v1` on both `archive_items` and any existing M1.1 `NEEDS_DATE` rows in `staging_journal` where `perceptual_hash IS NULL` (excluding valid `RAW` without embedded preview).
- `plan_inbox_ingest(batch_tz: str | None = None) -> DryRunPlan` — Runs `Crash-Reconcile First`, acquires `.agent.lock`, runs read-only Stages `1..7b` on `<STAGING_ROOT>/_inbox/`, persists immutable `DryRunPlan` (`TTL = 24h`, `source_scope` + `index_version`), releases `.agent.lock` before returning.
- `list_needs_date(filter_criteria: NeedsDateFilter | None = None) -> NeedsDateBatch` — Queries active `NEEDS_DATE` items from `staging_journal`, enriches `candidate_hints` (parent folder name, `mtime`, neighboring cluster timestamps, optional M1.2 VLM caption/date hint).
- `plan_needs_date_resolution(selection: NeedsDateFilter, resolution: NeedsDateResolution, batch_tz: str | None = None) -> DryRunPlan` — Validates user resolution (`§4.2.1` rules), enforces `DEC-053` isolation (`Stage 2 → 3 → 4 → 5a → 6 [6a → 6b → 6c] → 7 → 7b`), persists `DryRunPlan` with `mode = "NEEDS_DATE_REENTRY"`.
- `execute_plan(plan_token: str) -> ExecutionResult` — Re-acquires `.agent.lock`, runs `Crash-Reconcile First`, validates `plan_token` (`PENDING`, not expired, atomic transition to `EXECUTING`) + `StalenessGuard` (`source_scope`, `index_version`, target non-existence), executes `Stage 8` atomically (transitioning `dry_run_plans.status` to `CONSUMED` or `ABORTED`), and releases lock.
- *[M1.2 Only]* `get_pending_dry_run_plan(plan_token: str) -> DryRunPlan | None` — Read-only lookup of a valid `PENDING` non-expired `DryRunPlan` for UI/Agent confirmation previews before `execute_plan`.
- *[M1.2 Only]* `get_preferences() -> PreferenceSnapshot` — Reads clamped M1.2 thresholds (`ADR-003`).
- *[M1.2 Only]* `propose_preference_change(key: str, value: float | None = None, reset: bool = False) -> PendingPreferenceChange` — Validates range synchronously (or prepares single/all reset; failing fast with `PolicyError` if outside `CLAMP_BOUNDS`) without writing to SQLite (`DEC-050`).
- *[M1.2 Only]* `commit_preference_change(proposal_token: str, actor: Literal["cli", "agent_confirmed"]) -> PreferenceSnapshot` — Persists validated change after explicit confirmation (and consumes single-use token).

### 3.2 DTO Schemas (Aligned with `prd.md §3`)

| DTO | Exact Fields |
| :--- | :--- |
| **`IndexStats`** | `total_files: int`, `new_indexed: int`, `skipped_unchanged: int`, `pruned_deleted: int`, `corrupt_logged: int`, `duration_sec: float`, `index_version: int` |
| **`DryRunPlan`** | `plan_token: str`, `created_at: datetime`, `expires_at: datetime`, `index_version: int`, `mode: Literal["INBOX", "NEEDS_DATE_REENTRY"]`, `source_scope: list[ScopedFileSnapshot]`, `archive_actions: list[PlannedAction]`, `review_actions: list[PlannedAction]`, `needs_date_actions: list[PlannedAction]`, `cleanup_actions: list[CleanupAction]`, `warnings: list[PlanWarning]` |
| **`NeedsDateBatch`** | `needs_date_batch_id: str`, `filter_criteria: NeedsDateFilter`, `items: list[NeedsDateItem]` where `NeedsDateItem` = `(item_id, source_path, current_path, xmp_source_path, original_inbox_folder, anomaly_reasons, camera, current_timestamp, date_source, candidate_hints)` |
| **`ExecutionResult`** | `plan_token: str`, `status: Literal["SUCCEEDED", "PARTIAL_ERROR_ISOLATED", "ABORTED_CONFLICT", "ABORTED_VOLUME_IO", "ABORTED_STALE"]`, `archived_count: int`, `quarantined_count: int`, `needs_date_count: int`, `unlinked_junk_count: int`, `error_isolated_count: int`, `errors: list[ExecutionError]` |
| **`ProgressEvent`** | `stage: str`, `processed_count: int`, `total_count: int`, `current_item: str | None`, `message: str` |

### 3.3 CLI Command Surface (`photo-agent`)

```text
photo-agent [--library PATH | --archive-root PATH] [--incoming PATH | --staging-root PATH] \
            [--data-dir PATH] [--profile PATH] COMMAND ...
  # Workspace-scoped precedence (CR-002 / DEC-055): CLI flags > Envvars > Saved profile
  # (~/.config/photo-library-agent/profile.json, or ${XDG_CONFIG_HOME}/photo-library-agent/profile.json,
  # or --profile / PLA_PROFILE override; 0o600 in 0o700 dir, O_NOFOLLOW) > fail-fast PolicyError (exit 2).
  # main_callback keeps root resolution lazy so --help, setup, and config show work when unconfigured,
  # and profile I/O resides in config.py (cli/app.py keeps zero direct os/pathlib writes).
  # Conflicting same-tier dual-alias flags/envvars (--library vs --archive-root on CLI,
  # PLA_LIBRARY vs PLA_ARCHIVE_ROOT in env when no CLI flag in that pair is passed) fail fast with PolicyError.
  # Overriding --library vs saved profile NEVER reuses profile.data_dir or profile.batch_tz and requires --incoming.
  # Omitting --data-dir auto-derives OS app-data dir:
  #   ${XDG_DATA_HOME}/photo-library-agent/libraries/<slug>-<sha256_12>/ (when XDG_DATA_HOME set)
  #   else macOS ~/Library/Application Support/photo-library-agent/libraries/<slug>-<sha256_12>/
  #   else Linux ~/.local/share/photo-library-agent/libraries/<slug>-<sha256_12>/
  # If an auto-derived data_dir has no library.db yet while ./sandbox/data/library.db exists in CWD,
  # emit a non-mutating stderr warning pointing to --data-dir ./sandbox/data (safe for --json stdout).
photo-agent setup [--library PATH | --archive-root PATH] [--incoming PATH | --staging-root PATH] \
                  [--data-dir PATH] [--profile PATH] [--tz TZ] [--clear-tz] [--yes] [--json]
                  # [M1.2 CR-002: warns+confirms/--yes on missing --library dir or existing profile overwrite]
photo-agent config show [--json]                                                                   # [M1.2 CR-002: read-only diagnostic; returns exit 0 with configured=false when unconfigured]
photo-agent index [--json]                                  # [M1.2 adds: --backfill-phash]
photo-agent ingest [--tz +02:00|Europe/Kyiv] [--yes] [--json]
photo-agent apply <plan_token> [--json]             # Explicit two-step execution of a previously previewed DryRunPlan
photo-agent needs-date list [--batch-id ID] [--folder NAME] [--camera STR] [--reason CODE] [--ids ID1,ID2] [--json]
photo-agent needs-date resolve [--batch-id ID | --ids ID1,ID2 | --folder NAME | ...] \
    (--assign-date ISO | --assign-approx YYYY[-MM[-DD]] | --use-mtime | --clock-shift +02:00:00 | --tz-retag +02:00 | --confirm-existing) \
    [--confirm-pre-1995] [--tz +02:00] [--yes] [--json]
    # Note: --use-mtime added in M1.2 (CR-001 / DEC-054)
photo-agent reconcile [--json]
photo-agent prefs show [--json]                    # [M1.2 only]
photo-agent prefs set <key> <value> [--json]       # [M1.2 only] (fail-fast PolicyError if out of bounds)
photo-agent prefs reset [<key> | --all] [--json]   # [M1.2 only]
photo-agent chat [--tz +02:00|Europe/Kyiv] [--model MODEL]  # [M1.2 only] interactive Agent session
```

**Note on `--yes` vs Safety (`DEC-014`):** `ingest` and `needs-date resolve` **always** generate and print the full `DryRunPlan` summary first (`plan_token`, counts, destinations, `.png`/`.3gp` fallback warnings) before prompting `[y/N]`; `--yes` only skips the interactive stdin prompt in scripted runs after printing `DryRunPlan`, while `photo-agent apply <plan_token>` executes a previously inspected `DryRunPlan` in strict two-step CLI/agent workflows.

**Exit Codes:** `0` Success / Clean abort on user decline; `2` Validation / `PolicyError` / invalid user input; `3` `.agent.lock` busy; `4` Plan stale / expired / `DEC-037` `FileExistsError` abort / Crash-Reconcile source-compromised conflict / `ExternalToolError`; `5` Volume I/O abort (`ENOSPC`/`EIO`/`EROFS`/`EACCES`).

---

## 4. Data Architecture & SQLite DDL (`ADR-001`)

Database location: `<DATA_ROOT>/library.db` (strictly outside `<ARCHIVE_ROOT>`, e.g. auto-derived per-library OS app-data `~/Library/Application Support/photo-library-agent/libraries/<slug>-<sha256_12>/library.db`, `${XDG_DATA_HOME:-~/.local/share}/photo-library-agent/libraries/<slug>-<sha256_12>/library.db`, or explicit `--data-dir` / `sandbox/data/library.db`).

### 4.1 Connection Pragmas
Applied on every connection open:
```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
PRAGMA temp_store = MEMORY;
PRAGMA cache_size = -32768; -- ~32 MiB cap for 8 GB M1 budget
```

### 4.2 Authoritative SQLite DDL (`schema_version = 1`)

```sql
CREATE TABLE IF NOT EXISTS index_metadata (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    schema_version INTEGER NOT NULL,
    index_version INTEGER NOT NULL DEFAULT 0,
    perceptual_hash_algo_version TEXT NOT NULL DEFAULT 'phash_dct64_v1',
    last_scan_at TEXT
);

INSERT OR IGNORE INTO index_metadata (id, schema_version, index_version, perceptual_hash_algo_version)
VALUES (1, 1, 0, 'phash_dct64_v1');

CREATE TABLE IF NOT EXISTS archive_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL UNIQUE,                  -- Relative path under <ARCHIVE_ROOT> (POSIX normalized)
    media_type TEXT NOT NULL CHECK (media_type IN ('photo', 'video')),
    format_ext TEXT NOT NULL,                   -- Lowercase dotless or dotted ext, e.g. '.jpg'
    size INTEGER NOT NULL,
    mtime INTEGER NOT NULL,                     -- mtime_ns for exact incremental rescan stability
    width INTEGER,
    height INTEGER,
    original_sha256 TEXT NOT NULL,
    post_edit_sha256 TEXT,
    xmp_sha256 TEXT,                            -- NULL when no archived <canonical_stem>.<ext>.xmp exists
    pixel_hash TEXT,                            -- Standard decoded photos only; NULL for RAW/video/corrupt
    perceptual_hash INTEGER,                    -- M1.2 64-bit signed int bit-cast of uint64; NULL in M1.1 or RAW w/o preview
    exif_make TEXT,
    exif_model TEXT,
    exif_completeness_score INTEGER NOT NULL DEFAULT 0,
    content_identifier TEXT,                    -- Apple:ContentIdentifier / QuickTime:ContentIdentifier
    original_exif_date TEXT,                    -- Raw pre-edit primary timestamp string
    date_precision TEXT NOT NULL CHECK (date_precision IN (
        'exact', 'filename_parsed', 'shifted_clock', 'day_approx', 'month_approx', 'year_approx', 'legacy_unparsed'
    )),
    date_source TEXT CHECK (date_source IN (
        'internal_exif', 'container_tag', 'internal_xmp', 'sidecar_xmp', 'filename_parsed',
        'inherited_raw', 'manual_exact', 'manual_shift', 'manual_tz', 'manual_approx', 'archive_path'
    )),
    approx_bucket TEXT CHECK (approx_bucket IN (
        'm1_default', 'morning', 'midday', 'sunset', 'evening', 'night'
    )),
    resolved_timestamp TEXT,                    -- ISO-8601 string (preserving offset when present)
    counter_seq INTEGER,                        -- Integer <NNNN> for month_approx/year_approx
    is_unreadable INTEGER NOT NULL DEFAULT 0,   -- 1 if archive file was unreadable/corrupt during UC-10 scan
    error_note TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_archive_orig_sha ON archive_items(original_sha256);
CREATE INDEX IF NOT EXISTS idx_archive_post_sha ON archive_items(post_edit_sha256) WHERE post_edit_sha256 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_archive_pixel ON archive_items(pixel_hash) WHERE pixel_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_archive_cid ON archive_items(content_identifier) WHERE content_identifier IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_archive_precision_ts ON archive_items(date_precision, resolved_timestamp);

CREATE TABLE IF NOT EXISTS folder_cursors (
    folder_key TEXT PRIMARY KEY,                -- 'YYYY' or 'YYYY-MM'
    anchor_date TEXT NOT NULL,                  -- 'YYYY-MM-DD'
    anchor_time TEXT NOT NULL,                  -- 'HH:MM:SS'
    max_counter_seq INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS dry_run_plans (
    plan_token TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('INBOX', 'NEEDS_DATE_REENTRY')),
    index_version INTEGER NOT NULL,
    source_scope_json TEXT NOT NULL,            -- Exact set of ScopedFileSnapshot (path, size, mtime_ns)
    plan_payload_json TEXT NOT NULL,            -- Full serialized DryRunPlan
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'EXECUTING', 'CONSUMED', 'EXPIRED', 'ABORTED'))
);

CREATE TABLE IF NOT EXISTS staging_journal (
    item_id TEXT PRIMARY KEY,                   -- UUIDv4
    item_type TEXT NOT NULL CHECK (item_type IN ('MEDIA', 'STANDALONE_XMP')),
    needs_date_batch_id TEXT,
    source_path TEXT NOT NULL,                  -- Original path when ingested from _inbox/
    current_path TEXT NOT NULL,                 -- Current actual location on disk
    file_size INTEGER NOT NULL DEFAULT 0,
    staged_tmp_path TEXT,
    staged_xmp_tmp_path TEXT,
    target_path TEXT,
    xmp_source_path TEXT,
    xmp_target_path TEXT,
    media_target_placed INTEGER NOT NULL DEFAULT 0, -- 1 once Stage 8 creates target_path (AUD-002 orphan guard)
    original_inbox_folder TEXT,
    anomaly_reasons_json TEXT NOT NULL DEFAULT '[]',
    pre_1995_confirmed INTEGER NOT NULL DEFAULT 0,
    richer_exif_for_phase2 INTEGER NOT NULL DEFAULT 0,
    original_sha256 TEXT NOT NULL,
    post_edit_sha256 TEXT,
    original_xmp_sha256 TEXT,                   -- Pre-edit hash of xmp_source_path (decomposes L1 xmp_sha256)
    post_edit_xmp_sha256 TEXT,                  -- Post-edit hash after Stage 8 Step 3 XMP write
    pixel_hash TEXT,
    perceptual_hash INTEGER,
    width INTEGER,
    height INTEGER,
    exif_make TEXT,
    exif_model TEXT,
    exif_completeness_score INTEGER NOT NULL DEFAULT 0,
    content_identifier TEXT,
    original_exif_date TEXT,
    date_precision TEXT CHECK (date_precision IN (
        'exact', 'filename_parsed', 'shifted_clock', 'day_approx', 'month_approx', 'year_approx', 'legacy_unparsed'
    )),
    date_source TEXT CHECK (date_source IN (
        'internal_exif', 'container_tag', 'internal_xmp', 'sidecar_xmp', 'filename_parsed',
        'inherited_raw', 'manual_exact', 'manual_shift', 'manual_tz', 'manual_approx', 'archive_path'
    )),
    approx_bucket TEXT CHECK (approx_bucket IN (
        'm1_default', 'morning', 'midday', 'sunset', 'evening', 'night'
    )),
    resolved_timestamp TEXT,
    counter_seq INTEGER,
    prior_execution_state TEXT CHECK (prior_execution_state IN ('NEEDS_DATE')),
    rollback_snapshot TEXT,                     -- JSON of pre-plan NeedsDate state (domain_rules.md §7)
    execution_state TEXT NOT NULL CHECK (execution_state IN (
        'PLANNED', 'PRE_HASH_SAVED', 'STAGED_METADATA_WRITTEN', 'ARCHIVED', 'QUARANTINED', 'NEEDS_DATE'
    )),
    planned_action TEXT CHECK (planned_action IN ('ARCHIVE', 'QUARANTINE', 'NEEDS_DATE')),
    plan_token TEXT REFERENCES dry_run_plans(plan_token),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_journal_state ON staging_journal(execution_state);
CREATE INDEX IF NOT EXISTS idx_journal_batch ON staging_journal(needs_date_batch_id) WHERE needs_date_batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_journal_plan ON staging_journal(plan_token) WHERE plan_token IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_journal_orig_sha ON staging_journal(original_sha256);
CREATE INDEX IF NOT EXISTS idx_journal_pixel ON staging_journal(pixel_hash) WHERE pixel_hash IS NOT NULL;

-- Forward-only migration schema_version = 2 (added strictly in Milestone 1.2):
-- Executed atomically inside an explicit BEGIN IMMEDIATE transaction (re-checking schema_version == 1
-- under transaction lock without sqlite3 executescript(), preventing concurrent connect() TOCTOU):
--   1. Create preference_memory table below.
--   2. Rebuild archive_items & staging_journal tables preserving all rows, archive_items.id values,
--      and all 10 indexes to extend CHECK (date_source IN (...)) with 'manual_mtime' (CR-001 / DEC-054):
--      ('internal_exif', 'container_tag', 'internal_xmp', 'sidecar_xmp', 'filename_parsed',
--       'inherited_raw', 'manual_exact', 'manual_mtime', 'manual_shift', 'manual_tz',
--       'manual_approx', 'archive_path').
--   3. Update index_metadata SET schema_version = 2 WHERE id = 1.
CREATE TABLE IF NOT EXISTS preference_memory (
    key TEXT PRIMARY KEY CHECK (key IN (
        'blur_laplacian_threshold',
        'exposure_clip_ratio',
        'variant_similarity_threshold',
        'burst_similarity_threshold'
    )),
    value REAL NOT NULL CHECK (typeof(value) IN ('real', 'integer')),
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL CHECK (updated_by IN ('default', 'cli', 'agent_confirmed'))
);
```

### 4.3 `archive_items` Path & Incremental Scan Rules (`UC-10`)
- **`archive_items.path` storage:** Stored relative to `<ARCHIVE_ROOT>` using POSIX `/` separators and Unicode `NFC` normalization (`unicodedata.normalize("NFC", rel_path)`) so moving `<ARCHIVE_ROOT>` mount path or macOS `NFD`/`NFC` filename encoding differences never break Ukrainian month folder matching (`01 Січень`..`12 Грудень`) or incremental lookups.
- **Change Detection Key:** Compare `(size, mtime_ns)`. If unchanged on incremental rescan, skip SHA-256, `exiftool`, and `pixel_hash` (`<= 30s` SLA).
- **Canonical Archive Path Parser:**
  1. `<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>)(?:_\d{2,})?.<ext>` → defaults to `date_precision = 'exact'`, `date_source = 'archive_path'` unless row already exists in `archive_items` with finer `date_precision`/`date_source` (e.g. `day_approx`, `filename_parsed`, `shifted_clock`).
  2. `<YYYY>/<MM Місяць>/<YYYY-MM> (<NNNN>)(?:_\d{2,})?.<ext>` → `date_precision = 'month_approx'`, `date_source = 'archive_path'`, `counter_seq = int(NNNN)`.
  3. `<YYYY>/<YYYY> (<NNNN>)(?:_\d{2,})?.<ext>` → `date_precision = 'year_approx'`, `date_source = 'archive_path'`, `counter_seq = int(NNNN)`.
  4. Non-canonical paths → `date_precision = 'legacy_unparsed'`, `date_source = 'archive_path'`.
- **Monotonic `folder_cursors` Initialization & Rescan Update:**
  - Scan **all supported media files** matching `^<YYYY(-MM)?> \((\d+)\)(?:_\d{2,})?$` (ignoring `.xmp` and non-media files), regardless of EXIF validity, computing `scanned_max_seq`.
  - Update `max_counter_seq = max(existing.max_counter_seq, scanned_max_seq)` (monotonic — never decrements on external file deletion!).
  - Derive `anchor_date`/`anchor_time` monotonically (`max`) strictly from those matched counter files whose EXIF/resolved date lies inside the target `YYYY-MM` or `YYYY` range (`UC-07(c)` ignores `2025` corrupt EXIF inside `2009-07/` while keeping its counter slot reserved).
- **Archive `.xmp` Indexing:** Paired `<canonical_stem>.<ext>.xmp` inside `<ARCHIVE_ROOT>` updates `xmp_sha256` on the parent media row; on Stage 8 `ARCHIVED` commit, `archive_items.xmp_sha256` is populated as `COALESCE(post_edit_xmp_sha256, original_xmp_sha256)` **strictly when `xmp_target_path` resides inside `<ARCHIVE_ROOT>`** (`RAW`, `.avi`/`.mpg`/`.mpeg`, or `DEC-030` `.png`/`.3gp` fallback), and set strictly to **`NULL`** when `xmp_target_path IS NULL` or routes to `_review/unsupported/` (`prd.md §4 FR-1`); unattached `.xmp` inside `<ARCHIVE_ROOT>` are logged as warnings read-only without aborting.

---

## 5. Tools Facade & Format / Metadata Matrix (`ADR-002`)

### 5.1 Stage 1 Pure-Python 4 KB Magic-Bytes Prefilter & Container Matrix (`DEC-031`, `DEC-046`)

Every file in `_inbox/` passes through a lightweight (~60-line) 4 KB header prefilter + `defusedxml` check (`magic_bytes.py`) before trusting extension, delegating deep TIFF/RAW format discrimination (`FileTypeExtension` / `DNGVersion`) and full structural integrity checks to the already-mandatory Stage 1 `ExifToolBatchAdapter` and Stage 2 `Pillow`/`pillow-heif` passes:

| Extension(s) | 4 KB Prefilter Check + Stage 1/2 Verification | Mismatch / Excluded Examples → `_review/unsupported/` | Truncated / Unreadable → `_review/corrupted/` |
| :--- | :--- | :--- | :--- |
| `.jpg`, `.jpeg` | Starts with `FF D8 FF` + Stage 2 `Pillow` decode | WebP (`RIFF....WEBP`) or PNG (`89 50 4E 47`) saved as `.jpg` | 0-byte, truncated header, `Pillow` / `ExifTool` decode error |
| `.png` | Starts with `89 50 4E 47 0D 0A 1A 0A` + Stage 2 `Pillow` decode | JPEG/WebP/GIF saved as `.png` | 0-byte, corrupt chunk / `Pillow` decode error |
| `.heic`, `.heif` | ISO BMFF `ftyp` header with brands `{heic, heix, hevc, hevx, mif1, msf1, heim, heis}` + `pillow-heif` | `mp42`/`isom` video or JPEG saved as `.heic` | 0-byte, malformed ISO box, `pillow-heif` decode error |
| `.tiff`, `.tif`, `.cr2`, `.nef`, `.arw`, `.dng` | TIFF header (`II*\x00` / `MM\x00*` / BigTIFF) + Stage 1 `ExifTool` `FileTypeExtension` / `DNGVersion` exact match | PNG/JPEG/WebP renamed to `.dng`/`.nef`, or `.nef` disguised as `.tif`/`.cr2` (`DEC-046`) | 0-byte or `ExifTool` `FileCorruptedError` |
| `.mov`, `.mp4`, `.m4v`, `.3gp` | ISO BMFF `ftyp` family check (`qt  `, `isom`/`mp4*`, `M4V `, `3gp*`/`3g2*`) + Stage 1 `ExifTool` | `heic` image or `.mkv` (`1A 45 DF A3`) saved as `.mp4`; `.mov` saved as `.avi` | 0-byte or `ExifTool` `FileCorruptedError` |
| `.avi` | `RIFF....AVI ` prefix + Stage 1 `ExifTool` | `RIFF....WEBP` or MP4 renamed to `.avi` | 0-byte or `ExifTool` `FileCorruptedError` |
| `.mpg`, `.mpeg` | MPEG sync prefix (`00 00 01 BA`, `00 00 01 B3`, or `0x47` TS cadence) + Stage 1 `ExifTool` | MP4/AVI/MKV renamed to `.mpg` | 0-byte or `ExifTool` `FileCorruptedError` |
| `.xmp` | Restricted XML parse (`defusedxml` / entity-disabled parser) with `<x:xmpmeta` or `<rdf:RDF` root | Unattached/ambiguous/excluded `.xmp` → `_review/unsupported/` | Malformed XML / XXE payload → `_review/corrupted/` |
| Excluded (`.webp`, `.gif`, `.aae`, `.mts`, `.mkv`, `.raf`, non-media) | Extension allowlist check | Always `_review/unsupported/` (`DEC-025`, `DEC-031`) | N/A |

### 5.2 Persistent `ExifToolBatchAdapter`, Decoder Guard & Error Classification

- Spawned as **one** persistent `exiftool -stay_open True -@ - -common_args -charset filename=UTF8 -charset iptc=UTF8 -G1 -a -s -n -json` process in the coordinator, processing chunks of 50–100 paths per `-execute<id>` (with per-chunk timeout, process restart on hang, and single-file read fallback if a chunk fails—scaling `> 1` `ExifTool` daemon only if local 100k benchmarks prove it necessary).
- **Arg-Injection & Stream Safety (`ADR-002`):** Every path passed to `ExifTool` is canonicalized to an absolute POSIX path (`/...`, never starting with `-` or `@`). Paths containing `\n`, `\r`, or `\0` are strictly prohibited on the `-@ -` stdin stream (falling back to single-file direct `execve` `subprocess.run` without shell for read-only inspection, while Stage 8 metadata writes always operate on UUIDv4 `.tmp_staging/<item_id>.<ext>` filenames). Parse `-G1` group-prefixed JSON keys (`ExifIFD:*`, `IFD0:*`, `XMP-photoshop:*`, `QuickTime:*`, `RIFF:*`) and drain `stderr` asynchronously alongside `-execute<id>` sentinels. M1.2 `FFprobe` invokes `-protocol_whitelist file ... -- <abs_path>` and `FFmpeg` invokes `-protocol_whitelist file ... -i <abs_path>` after `lstat()` non-symlink/regular-file checks, canonical leading-`/` paths, and control-character rejection (`\n`/`\r`/`\0`) with bounded stream capture.
- **Image Decode Pool & Memory Caps:** Up to `min(4, os.cpu_count())` worker processes (`ProcessPoolExecutor` with `max_tasks_per_child=200`) strictly for `Pillow`/`pillow-heif` decoding during `UC-10` / `Stage 2` (`Stage 8` runs sequentially). `Pillow` enforces `Image.MAX_IMAGE_PIXELS = 100_000_000` (decompression bombs isolate to `_review/corrupted/`) and calls `img.close()` immediately after RGB byte extraction (`<= 1.5 GB` RSS).
- **Error Classifier:**
  1. `SystemIOError` (`errno` / stderr containing `No space left on device`, `Permission denied`, `Read-only file system`, `Input/output error`, `Device not configured`) → **Immediate Stage 8 Volume Abort**.
  2. `UnsupportedTagOrContainerError` (on `.png` / `.3gp` when writing `EXIF:*` / `Keys:*` / `XMP:*` yields ExifTool `"Writing of ... is not yet supported"` / `"Can't currently write"` without structural corruption) → **Triggers `DEC-030` `.xmp` fallback**.
  3. `FileCorruptedError` (ExifTool `"File format error"`, `"Bad ... directory"`, `"Truncated"`, `"Not a valid"`, non-zero exit on otherwise supported structure) → **Triggers `AUD-003` single-file `_review/corrupted/` isolation**.

### 5.3 Metadata Read / Write & Video Timezone Matrix (`DEC-021`, `DEC-029`, `DEC-030`, `DEC-039`, `DEC-040`, `DEC-043`, `DEC-048`, `DEC-052`)

| Format Group | Read Priority (Capture Timestamp) | Staged Write Behavior (Stage 8 Step 3) | Archived `.xmp` Disposition |
| :--- | :--- | :--- | :--- |
| **Self-contained Photos** (`.jpg`, `.jpeg`, `.heic`, `.heif`, `.tiff`, `.tif`, `.png`) | `EXIF:DateTimeOriginal` → `EXIF:CreateDate` → internal `XMP:DateCreated` → paired sidecar `XMP:DateCreated` (`DEC-040`) | Write `EXIF:DateTimeOriginal`, `EXIF:CreateDate`, `XMP:DateCreated` (+ `OffsetTimeOriginal` on `tz_retag`) onto `staged_tmp_path`; if `.png` hits `DEC-030` unsupported tag, leave media untouched & write `.tmp_staging/*.xmp` | Moves to `_review/unsupported/` (`DEC-029`, `DEC-040`), **unless** `.png` triggered `DEC-030` fallback → archived as `<canonical_stem>.<ext>.xmp` |
| **Self-contained Videos** (`.mov`, `.mp4`, `.m4v`, `.3gp`) | `Keys:CreationDate` → `QuickTime:CreationDate` → `MediaCreateDate` → `TrackCreateDate` → internal `XMP:DateCreated` → paired sidecar `XMP:DateCreated` (`AUD-005`) | Write `Keys:CreationDate` + `QuickTime:CreationDate` + internal `XMP:DateCreated` with **explicit TZ offset** (`DEC-043`); write `MediaCreateDate` + `TrackCreateDate` strictly in **UTC** (`wall_clock - offset`); `.3gp` `DEC-030` fallback writes `.xmp` with explicit offset | Moves to `_review/unsupported/`, **unless** `.3gp` triggered `DEC-030` fallback → archived as `<canonical_stem>.<ext>.xmp` |
| **Camera RAW** (`.cr2`, `.nef`, `.arw`, `.dng`) | `EXIF:DateTimeOriginal` → `EXIF:CreateDate` → internal `XMP:DateCreated` → paired sidecar `XMP:DateCreated` | **NEVER invoke `exiftool` on RAW binary.** Only write/update `staged_xmp_tmp_path` (`XMP:DateCreated` [+ offset if `tz_retag`]) when write-back or existing `.xmp` update is needed | Archived as `<canonical_stem>.<ext>.xmp` when created/present |
| **Legacy Videos** (`.avi`, `.mpg`, `.mpeg`) | `RIFF:DateTimeOriginal` / `EXIF:DateTimeOriginal` → `MediaCreateDate` → `TrackCreateDate` → paired sidecar `XMP:DateCreated` (`DEC-048`) | **NEVER invoke `exiftool` on `.avi`/`.mpg`/`.mpeg` binary.** Write/update `staged_xmp_tmp_path` (`XMP:DateCreated` with **explicit TZ offset** per `DEC-043`, `DEC-048`) unless incoming `.xmp` already has valid matching explicit offset (`Direct Move`) | Archived as `<canonical_stem>.<ext>.xmp` |

**Timezone Localization Rules (`DEC-021`, `DEC-043`, `DEC-048`):**
- Priority for resolving `<target_tz>`: `1. user_batch_tz` → `2. video_gps_tz` (via offline `timezonefinder` polygon lookup on valid non-`(0.0, 0.0)` GPS coordinates!) → `3. macOS host local timezone` (`datetime.now().astimezone().tzinfo`).
- **Explicit non-UTC offset** (`+09:00`, `-05:00`) in `Keys:CreationDate`, `QuickTime:CreationDate`, `XMP:DateCreated`, or legacy container tags: preserve local wall-clock time unless `clock_shift Δt` / `tz_retag` applied.
- **Explicit UTC (`Z` or `+00:00`)** on *any* video, OR **naive container tags** (`MediaCreateDate`, `TrackCreateDate`, `QuickTime:CreationDate` w/o offset) on *self-contained* videos: interpret instant as UTC and convert to `<target_tz>` wall-clock time.
- **Naive `RIFF`/`EXIF`/`MediaCreateDate`/`TrackCreateDate` on legacy `.avi`/`.mpg`/`.mpeg`** (`DEC-048`), **naive `XMP:DateCreated` (internal or sidecar) on any video** (`DEC-043`), and **`filename_parsed`/`assign_date`/`assign_approx` on any video**: treat timestamp strictly as **local wall-clock time** in `<target_tz>` without shifting the local hour, attaching `<target_tz>` offset on write and subtracting `<target_tz>` to derive UTC `MediaCreateDate`/`TrackCreateDate`.

*(Offline GPS-to-Timezone Dependency: `timezonefinder` [pure Python + bundled compact binary polygon data, zero network] resolves `(lat, lon) -> IANA tz -> historical offset at capture date via stdlib zoneinfo.ZoneInfo`!)*

---

## 6. Detailed Pipeline Specification (Stages 1–8)

### 6.1 Run Modes & Scope Isolation (`DEC-053`)
- **Mode `INBOX`:** Scans `_inbox/` recursively. Stages `3`, `4`, `5a`, `5b`, `6b` may match/quarantine companions or superseded duplicates in existing `_needs_date/` (`source_scope` locks `_inbox/` excl. OS junk + all referenced/matched/quarantined `_needs_date/` items).
- **Mode `NEEDS_DATE_REENTRY` (`NeedsDateBatch`):** Operates **strictly** on selected `NeedsDateBatch` items through:
  `Stage 2 (dups vs <ARCHIVE_ROOT> & batch) → Stage 3 (clutter + cascade strictly within selected NeedsDateBatch) → Stage 4 (companions + DEC-045 strictly within (needs_date_batch_id, original_inbox_folder, stem)) → Stage 5a (dups vs remaining _needs_date/) → Stage 6 (Step 6a bursts → Step 6b global variants across <ARCHIVE_ROOT>, remaining _needs_date/, & batch excl. intra-burst pairs & DEC-051 archive RAW → Step 6c burst keeper) → Stage 7 (low_quality) → Stage 7b (final naming & cursors) → Stage 8`.
  - **Forbidden:** Reading/mutating `_inbox/` OR mutating unselected `_needs_date/` items in Stages `3` or `4` (`DEC-053`). Stage `5b` NEVER runs ahead of `Step 6a` (`DEC-041`). Redundant Tier 2 anomaly re-checks are skipped (`DEC-023`).

### 6.2 Stage 1 — Hygiene, Integrity, `.xmp` Binding & Collision Suffixing
1. Filter out OS junk (`.DS_Store`, `._*`, `Thumbs.db`) into `DryRunPlan.cleanup_actions` (`unlink` strictly post-Stage 8 per `DEC-044`). Never touch non-agent `*.partial` files.
2. Run pure-Python magic-bytes + container integrity check (`§5.1`) on all non-junk files:
   - Parse `.xmp` XML first (entity-disabled parser). Malformed `.xmp` → `STANDALONE_XMP` to `_review/corrupted/`.
   - 0-byte / unreadable / corrupt header supported media (+ exact `<stem>.<ext>.xmp`) → `_review/corrupted/`.
   - Excluded extensions (`.webp`, `.gif`, `.aae`, `.mts`, `.mkv`, etc.), non-media, and container/extension mismatches (`DEC-046`, e.g. `.png` saved as `.jpg`) (+ exact `<stem>.<ext>.xmp`) → `_review/unsupported/`.
3. Resolve remaining valid `.xmp` sidecars per `domain_rules.md §5.1` within each source directory using `NFC(stem).casefold()` (handling case-insensitive APFS & Unicode NFD/NFC seamlessly):
   - `<stem>.<ext>.xmp` binds strictly to `<stem>.<ext>`.
   - `<stem>.xmp` (only when candidate lacks `<stem>.<ext>.xmp`) priority: `1. unique RAW (<stem>.cr2/.nef/.arw/.dng)` → `2. unique still photo (.jpg/.jpeg/.heic/.heif)` when paired with `.mov` and no `RAW` → `3. unique surviving valid media sharing <stem>`. Multiple conflicting `RAW`s, multiple non-RAW pairs, redundant `<stem>.xmp` alongside `<stem>.<ext>.xmp`, or unattached `.xmp` → `STANDALONE_XMP` to `_review/unsupported/`.
4. **Staging Filename Collision Helper (`resolve_staging_path`):**
   - Given target dir (`_needs_date/` or `_review/<bucket>/`) and desired filename `<stem>.<ext>`:
     - Track virtual planned set `reserved_paths` + existing disk paths using normalized case-folded key `unicodedata.normalize("NFC", path).casefold()` so `Photo.jpg` and `photo.jpg` trigger deterministic collision suffixing cross-platform (preventing APFS `FileExistsError`).
     - Try `<stem>.<ext>` → `<stem>__<sha256[:6]>.<ext>` → `<stem>__<sha256[:6]>_01.<ext>`, `_02`, ...
     - For a bound valid `.xmp` moving alongside parent media (`AUD-008`): normalize its destination to **`<parent_final_staging_stem>.<parent_ext>.xmp`** (applying full Staging Collision suffixing `__<xmp_sha256[:6]>`, `_01` if that normalized `.xmp` path itself collides).
     - For discarded `.xmp` moving to `_review/unsupported/` when self-contained media archives (`DEC-040`): keep `<original_xmp_stem>.xmp` + apply `resolve_staging_path`.

### 6.3 Stage 2 & Stage 5a — Exact & Pixel Deduplication + EXIF Score
- Compute `original_sha256` (64 KB streaming chunks).
- For standard supported photos (`.jpg`, `.jpeg`, `.heic`, `.heif`, `.png`, `.tiff`, `.tif`), decode upright RGB and compute `pixel_hash_v1` (`ADR-004`). Any image failing decode → `_review/corrupted/` (`§6.2` `AUD-003`). Videos and `RAW` skip `pixel_hash`.
- **EXIF Completeness Score (`0..5`):** +1 for each valid non-empty field:
  1. Non-Tier-1 valid `DateTimeOriginal` (excluding `0000:00:00`, `1970-01-01`, `1904-01-01`, `> now+24h`, unconfirmed `< 1995`)
  2. Non-empty `Make`
  3. Non-empty `Model`
  4. Valid non-`(0.0, 0.0)` `GPSLatitude` + `GPSLongitude`
  5. Non-empty `LensModel`
- **Stage 2 Resolution (`byte_exact` then `pixel_exact`):**
  - Match vs `<ARCHIVE_ROOT>`: keep `<ARCHIVE_ROOT>` untouched (`DEC-004`), route incoming to `_review/duplicates/` (set `richer_exif_for_phase2 = True` if incoming `exif_completeness_score > archive.exif_completeness_score`).
  - Match within batch: keep highest `(exif_completeness_score, file_size, -lexicographical_name)`, others → `_review/duplicates/`.
- **Stage 5a Resolution (`_inbox/` ↔ `_needs_date/`, `DEC-034`):**
  - Executed after Stage 5 timestamps & anomalies resolve.
  - If incoming `_inbox/` is clean (`anomaly_reasons == []`), incoming wins and existing `_needs_date/` item queues → `_review/duplicates/`.
  - If incoming `_inbox/` has Tier 1/2 anomalies, existing `_needs_date/` item stays and incoming routes → `_review/duplicates/`.

### 6.4 Stage 3 & Stage 4 — Clutter, Companion Cascade & `RAW+JPEG`
- **Stage 3 (`screenshots > variants`):**
  - *M1.1:* Match case-insensitive `EXIF:UserComment == "Screenshot"`, `"Screenshot"`/`"screencapture"` in `PNG:Software` / `IFD0:Software` / `EXIF:Software` / `XMP:CreatorTool`, filename prefix `Screenshot_`, `Screenshot `, `Screen Shot `, `Знімок екрана`, `Скріншот`, OR non-camera `.png` (`Make` & `Model` both absent) matching either `(W, H)` or `(H, W)` in `domain_rules.md §6.3` mobile/desktop sets (`DEC-024`, `DEC-033`). Never match `Apple:ImageCaptureType == 1` (`ProRAW`) or untagged `.jpg` by dimensions in M1.1.
  - *M1.2:* Add VLM clutter classifier (`screenshot`, `photo_of_screen` `#9` — conservatively distinguishing full-frame device/monitor photos from ordinary indoor photos with a TV/laptop in the background — `receipt`, `document`, `meme`) on remaining photos (`ADR-005`).
  - *Cascade:* Any companion (`ContentIdentifier` Live `.mov <= 5s`, or `RAW` matching `§5.1`) routes directly to `_review/screenshots/` (scoped strictly within selected `NeedsDateBatch` during `NeedsDateBatch` re-entry per `DEC-053`).
- **Stage 4 (Companions → `_review/variants/`):**
  - Exclude Stage 1–3 quarantined anchors.
  - *Live Photo `.mov`:* `duration <= 5.0s` AND `QuickTime:ContentIdentifier == Apple:ContentIdentifier` of still `.jpg/.jpeg/.heic/.heif` (in `_inbox/`, `_needs_date/`, or `archive_items` for `INBOX` mode; strictly selected `NeedsDateBatch` + `archive_items` for `NEEDS_DATE_REENTRY` per `DEC-053`).
  - *`RAW + JPEG/HEIC/HEIF` (incl. ProRAW `.dng+.heic`):*
    - M1.1: In `INBOX` mode, match within `(dirname, NFC(base_stem).casefold())` inside `_inbox/` OR between `_inbox/` and `_needs_date/` sharing `(original_inbox_folder, NFC(base_stem).casefold())` (`domain_rules.md §5.1`, quarantining the paired `RAW` to `_review/variants/` under `source_scope`); in `NeedsDateBatch` re-entry, match strictly within selected `(needs_date_batch_id, original_inbox_folder, NFC(base_stem).casefold())` per `DEC-053`. Guard against conflicting `Make`/`Model` (when both non-empty), conflicting `DateTimeOriginal > 1s` (UTC if both carry offsets, else wall-clock), or differing orientation-invariant aspect ratio `|r1 - r2| / max(r1, r2) > 0.01` where `r = max(W,H)/min(W,H)`.
    - **Date Inheritance (`DEC-045`):** If paired still photo (within active `_inbox/` or active `NeedsDateBatch`—or incoming `_inbox/` still matching `_needs_date/` `RAW`) has `missing_date` / `zero_date` (and has NOT already been assigned a `manual_*` resolution such as `manual_mtime`) AND paired `RAW` has a valid non-Tier-1 capture date (`!missing && !zero && !epoch_reset && !future && !pre_1995`), copy date to still photo (`date_source = 'inherited_raw'`, forcing Stage 8 Step 3 Staged Write) while routing the paired `RAW` (+ bound `.xmp`) to `_review/variants/`.
    - M1.2: Extend `RAW+JPEG` matching across folders & `<ARCHIVE_ROOT>` requiring identical `Make + Model` + `DTO <= 1s` + `<= 1%` aspect ratio + `phash_dct64_v1 >= variant_similarity_threshold`. Preserve `DEC-035` / `DEC-051` exemption when incoming still photo matches an existing `<ARCHIVE_ROOT>` `RAW`.

### 6.5 Stage 5 — Timestamp Extraction, Tier 1/2 Anomalies & `_needs_date/` Rules
- **Filename Parser Patterns (`DEC-019`):** Strict calendar validation (`datetime.strptime` bounds check) on:
  - `(?<!\d)(\d{4})-(\d{2})-(\d{2}) \((\d{2})-(\d{2})-(\d{2})\)(?:_\d{2,})?(?!\d)`
  - `(?<!\d)(?:IMG|PXL|VID)_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?:\d{3})?(?:_\d{2,})?(?:\(\d+\))?(?!\d)`
  - `(?<!\d)(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?!\d)`
  - `WhatsApp (?:Image|Video) (\d{4})-(\d{2})-(\d{2}) at (\d{2})\.(\d{2})\.(\d{2})(?: \(\d+\))?(?!\d)`
  - `photo_(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})(?!\d)`
- **Tier 1 Hard Anomalies:** `missing_date`, `zero_date`, `epoch_reset` (evaluated on both raw non-secondary tags & localized timestamps: `1970-01-01`, `1904-01-01`, or `1980-01-01`/`2000-01-01` at `00:00:00..00:05:00` or whenever `Make` & `Model` are both absent), `future_date` (`> now + 24h`), `pre_1995` (`< 1995-01-01`).
- **Tier 2 Soft Anomalies (`DEC-038`, `DEC-047`):**
  - `tag_discrepancy`: Photos `|DTO - CreateDate| > 24h` (ignoring `0000:00:00` secondary `CreateDate`) or `|resolved - filename| > 24h`; Videos max pairwise UTC spread `> 24h` across valid container tags or `|local_primary - filename| > 24h`.
  - `web_export_chaos`: Requires `Make` and `Model` both absent. Photos `|primary - internal XMP:DateCreated| > 60s` or `|primary/XMP - filename| > 60s`; Videos `|UTC primary container - UTC XMP:DateCreated| > 60s` (respecting `DEC-043`/`DEC-048` wall-clock rules!) or `|localized primary/XMP - filename| > 60s`.
  - Evaluated per `dirname(source_path)` strictly on surviving non-Tier-1 dated items (`Stages 1–4` & `Tier 1` excluded from numerator & denominator):
    - `batch_outlier`: If `N >= 5`, find maximum 14-day sliding window (`end - start <= 14 days`, tie-break count by newest window median). If window count `>= 0.80 * N`, compute `cluster_median`. Flag device groups `(Make, Model, BodySerialNumber|InternalSerialNumber)` (or `(Make, Model)`) whose group median differs from `cluster_median` by `> 30 days`, and flag `"unknown_camera"` items individually if `|ts - cluster_median| > 30 days`.
    - `tz_drift`: Partition surviving items into contiguous `<= 48h` sub-windows. Within each sub-window, cluster valid non-`(0,0)` GPS items by single-linkage Haversine distance `<= 500.0 m` (`AND`-filter); items lacking GPS join only if `<= 1` GPS spatial cluster exists in that sub-window. Compute item offsets (`EXIF:OffsetTimeOriginal` on photos; explicit offset in `Keys:CreationDate`/`QuickTime:CreationDate`/`XMP:DateCreated` or `DEC-021` video GPS offset—NEVER raw QuickTime UTC `MediaCreateDate`/`TrackCreateDate`; else `GPSTimeStamp + GPSDateStamp`). Named devices each cast `1` vote equal to their strict-majority (`> 50%`) mode offset (`"unknown_camera"` votes `0`). If a strict majority of offset-bearing named devices agree on `majority_offset`, flag any named device or `"unknown_camera"` item whose offset differs by `ΔH ∈ {±1..±26h}` (`±5 min` tolerance).
- **`_needs_date/` Action Validation Matrix (`DEC-039`, `DEC-052`, `DEC-054`):**
  - `assign_date` / `assign_approx`: Permitted on any `_needs_date/` item; validates output against `1970`, `1904`, `0000`, `> now+24h`, and `< 1995` (unless `--confirm-pre-1995`), exempting `1980-01-01`/`2000-01-01`.
  - `use_mtime` (`--use-mtime`, `CR-001`): Permitted on any selected `_needs_date/` item (reject non-empty `value` with `PolicyError` across `use_mtime` and `confirm_existing`; `filter_needs_date_items` guards out-of-range OS `st_mtime` with `file_mtime = "out_of_range"` instead of crashing); reads `current_path.lstat().st_mtime` (preserved across `EXDEV` copies too), validates **both** raw UTC `datetime.fromtimestamp(st_mtime, tz=UTC)` (`st_mtime == 0`, `1970-01-01`, `1904-01-01`, wrapping invalid OS `mtime` range errors in `PolicyError`) **and** localized timestamp (`DEC-021`: `batch_tz → GPS → host`) against `1970`, `1904`, `> now+24h`, and `< 1995` (unless `--confirm-pre-1995`; exempting `1980`/`2000`), sets `date_precision = 'exact'`, `date_source = 'manual_mtime'`, `requires_staged_write = True`, and skips `Step 6a` bursts on re-entry.
  - `clock_shift (Δt)` & `tz_retag (target_tz)`: Strictly rejected (`PolicyError`) if `missing_date` or `zero_date` in `anomaly_reasons[]`. `tz_retag` preserves local wall-clock time & target filename, sets offset tags to `target_tz`, and recomputes UTC `MediaCreateDate`/`TrackCreateDate = wall_clock - target_tz` (`DEC-052`).
  - `confirm_existing`: Strictly rejected if `missing_date`, `zero_date`, `future_date`, or `1970`/`1904` `epoch_reset` in `anomaly_reasons[]`, OR `pre_1995` without `--confirm-pre-1995`, OR `web_export_chaos` lacking valid `EXIF:DateTimeOriginal` (photo) / container tag (video). Triggers **Staged Write** whenever (a) any active anomaly requires tag alignment (`photo |DTO - CreateDate| > 24h` `tag_discrepancy`, video `tag_discrepancy`, or `web_export_chaos` with valid `DTO`/container tag on non-`RAW`; or `RAW` `tag_discrepancy` / `web_export_chaos` when `xmp_source_path IS NOT NULL` per `domain_rules.md §4.3`) OR (b) `date_source` requires deferred write (`filename_parsed`, `inherited_raw`, `internal_xmp`, `sidecar_xmp`, UTC/naive video, or `.avi`/`.mpg`/`.mpeg` lacking matching explicit-offset `.xmp`); otherwise **Direct Move** (including non-`RAW` `|EXIF - filename| > 24h` without internal tag conflict or deferred write, `batch_outlier`, `tz_drift`, confirmed `pre_1995`, `1980`/`2000`, and `RAW` `tag_discrepancy`/`web_export_chaos` without `xmp_source_path`).

### 6.6 Stage 5b, Stage 6 (`6a → 6b → 6c`) & Stage 7 (M1.2)
- **M1.2 Lazy Backfill for `NEEDS_DATE` Rows:** Before running `Stage 5b` or `Step 6b`, lazily compute and persist `phash_dct64_v1` (`staging_journal.perceptual_hash`) for any existing `NEEDS_DATE` row created under M1.1 where `perceptual_hash IS NULL` (`index_archive(backfill_phash=True)` skips corrupt previews read-only without mutating files; `plan_inbox`/`plan_reentry` `populate_missing_needs_date_phashes` isolates corrupt existing `_needs_date/` payloads to `_review/corrupted/` while leaving previewless `RAW`s undisturbed per `DEC-049`).
- **Stage 5b:** Runs ONLY on `INBOX` runs for Tier 1/2 items slated for `_needs_date/` against `<ARCHIVE_ROOT>`, existing `_needs_date/`, and other Tier 1/2 `_inbox/` items (`Step 6b` handles Tier 1/2 ↔ dated `_inbox/` after `Step 6a`).
- **Stage 6a (Intra-Batch Bursts):** Active-batch clean non-approx photos (`exact`, `filename_parsed`, `shifted_clock` only — excluding `manual_mtime` save-time resolutions per `DEC-054`; standalone `RAW` via embedded preview; skip `RAW` with absent preview). Sort by `(utc_or_local_ts, int_subsec_or_0, natural_filename)`. Chain consecutive items `(i, i+1)` sharing `(Make, Model)` (or `"unknown_device"` + normalized `long x short`) with `Δt <= 5.0s` AND `phash_similarity(i, i+1) >= burst_similarity_threshold`. Emit clusters with `len >= 2`.
- **Stage 6b (Symmetric Global Variants):** Evaluate ALL active items (outside-burst dated, individual burst frames, surviving Tier 1/2) symmetrically against `<ARCHIVE_ROOT>`, `remaining _needs_date/`, and other active items (explicitly skipping pairs inside the **same** `Step 6a` burst cluster and exempting incoming `.jpg`/`.jpeg`/`.heic`/`.heif` matching archived `RAW` per `DEC-051`) at `phash_similarity >= variant_similarity_threshold`. Winner priority within staging: `(width * height) → (HEIC == PNG == TIFF > JPEG > RAW) → EXIF score → byte_size → -filename`.
- **Stage 6c (Burst Keeper):** For each burst cluster with `>= 2` surviving frames after `Step 6b`, pick 1 `recommended_keeper` (VLM evaluation + fallback `blur_laplacian_score → min(exposure_clip_ratio) → EXIF score → byte_size → -filename`), others → `_review/bursts/`. Clusters reduced to `1` survivor dissolve cleanly to Stage 7.
- **Stage 7 (`low_quality`):** Check `blur` & `exposure` (`ADR-004`, skipping `RAW` preview `< 1024px`) and VLM `bad_framing` (skipping valid `RAW` if embedded preview is absent per `AUD-009`, isolating corrupt previews to `_review/corrupted/`).

### 6.7 Stage 7b — Final Naming, Collision Resolution & `approx` Allocation
Executed strictly **after** Stage 7 filtering so quarantined items never create `<NNNN>` gaps:
1. For `exact` / `filename_parsed` / `shifted_clock`: compute `<YYYY>/<MM Місяць>/<YYYY-MM-DD>/<YYYY-MM-DD> (<HH-MM-SS>).<ext>`; check both existing `<ARCHIVE_ROOT>` (`archive_items` + live `os.path.exists` check) and batch `reserved_archive_paths` using `NFC(path).casefold()`, appending `_01`, `_02`, ... on collision (`domain_rules.md §2.3`).
2. For `day_approx` / `month_approx` / `year_approx`:
   - Sort batch deterministically (`M1.1`: `(has_trailing_int desc, trailing_int asc, original_exif_delta, mtime_ns, natural_filename)`; `M1.2`: VLM time-of-day bucket + video keyframe / `midday` fallback + M1.1 tie-breaker within bucket).
   - **`day_approx`:** Fit chronologically inside `[bucket_start, bucket_end]` (`m1_default`: `13:00:00..23:59:59`; M1.2 buckets per `DEC-022`), skipping every second occupied on `<YYYY-MM-DD>` by prior/existing shots; attempt `+10s` from `max(bucket_start, max_existing_same_bucket + 10s)`, else `+1s` from `max(bucket_start, max_existing_same_bucket + 1s)`, else pack remaining free seconds in `[bucket_start, bucket_end]` at `+1s` before appending `_01`, `_02` at `bucket_end`.
   - **`month_approx` / `year_approx`:** Read `folder_cursors[folder_key]`, allocate `counter_seq = max_counter_seq + 1..` (`0001` zero-padded >= 4 digits), start synthetic anchor at `max(YYYY:MM:01 09:00:00, last_anchor + 10s)`; if `+10s > 23:59:59`, step `+1s` through `23:59:59` then advance anchor date `+1 day` at `09:00:00` with `PlanWarning`. Persist cursor updates **only** for committed `ARCHIVED` rows in Stage 8!

---

## 7. Stage 8 Execution Atomicity, Guardrails & Crash Recovery

### 7.1 Single-Writer Lock & Non-Overwriting Move Primitive
- **Lock:** `<STAGING_ROOT>/.agent.lock` (`fcntl.flock(LOCK_EX | LOCK_NB)`), held during planning (`Stages 1–7b`), `index_archive`, `reconcile`, and `Stage 8`—explicitly released between `DryRunPlan` generation and human approval.
- **Same-Volume Atomic Move:** `os.link(src, dst)` → verify destination exists & matches expected SHA-256 (if staged/copied) → `os.unlink(src)` strictly after media + optional `.xmp` moves complete. If `os.link` raises `FileExistsError` → **immediate `DEC-037` abort** (never overwrite!).
- **Cross-Volume Move (`errno.EXDEV`):** Create `.__agent_<uuid>.partial` in `dst.parent` using `os.open(..., os.O_WRONLY | os.O_CREAT | os.O_EXCL)`, stream copy + `fsync`, preserve `(st_atime_ns, st_mtime_ns)` from source via `os.utime` (`CR-001` `mtime` fidelity), verify `sha256`, `os.link(partial, dst)` (aborting on `FileExistsError` per `DEC-037`), `os.unlink(partial)`, and `os.unlink(src)` after media + `.xmp` both succeed.

### 7.2 `DryRunPlan` Staleness Guard (`domain_rules.md §7`)
Before Stage 8 begins (`Crash-Reconcile First` already ran under `.agent.lock`):
1. Atomically transition `dry_run_plans.status` from `'PENDING'` → `'EXECUTING'` only if `now <= expires_at` (`24h` TTL); mark expired `'PENDING'` rows as `'EXPIRED'`.
2. Verify `index_metadata.index_version == plan.index_version`.
3. Scan actual files in scope (ignoring `.DS_Store`, `._*`, `Thumbs.db`), storing raw OS paths alongside `NFC(path).casefold()` keys in `ScopedFileSnapshot`:
   - `INBOX` mode: entire `_inbox/` + all `_needs_date/` items in `plan.source_scope`.
   - `NEEDS_DATE_REENTRY` mode: selected `NeedsDateBatch` items (matching `filter_criteria`) + `_needs_date/` items referenced in `Stages 5a`/`6b` (strictly ignoring `_inbox/` and unselected Stages `3`/`4` `_needs_date/` items per `DEC-053`).
   - Verify exact set equality and `(size, mtime_ns)` equality for every file in `source_scope`, plus non-existence of every planned destination `target_path` / `xmp_target_path`. Any mismatch marks plan `ABORTED` and exits with code `4`.

### 7.3 Stage 8 Execution Steps & Error Isolation
1. **Commit `PRE_HASH_SAVED`:** Write `staging_journal` rows (`PRE_HASH_SAVED`, `media_target_placed = 0`, `original_sha256`, `original_xmp_sha256`, `file_size`, `exif_completeness_score`) for all planned items (`MEDIA` and `STANDALONE_XMP`), capturing `rollback_snapshot` JSON whenever `prior_execution_state == 'NEEDS_DATE'` (preserving `current_path`, `xmp_source_path`, `original_xmp_sha256`, `resolved_timestamp`, `date_precision`, `date_source`, `approx_bucket`, `counter_seq`, `pre_1995_confirmed`). *(New `_inbox` planning never converts existing `NEEDS_DATE` rows into `PLANNED`; `PLANNED` is used solely for transient uncommitted `_inbox` journal inserts if persisted before `PRE_HASH_SAVED`.)*
2. **Direct Move Path** (quarantines, `_needs_date/`, or clean archive items requiring no metadata edit): Pre-check non-existence of `target_path` and `xmp_target_path`; set `media_target_placed = 1` in `staging_journal` and move media FIRST (`current_path → target_path`), bound `.xmp` SECOND (`xmp_source_path → xmp_target_path`). If `target_path` itself raises `FileExistsError` (`DEC-037`), immediately reset `media_target_placed = 0` in `staging_journal`, mark plan `'ABORTED'`, and abort without touching the pre-existing destination file. If `xmp_target_path` raises `FileExistsError` (`DEC-037`) after `target_path` was linked, immediately verify `sha256(target_path) == original_sha256` (and same `(st_dev, st_ino)` on same volume), unlink the newly placed `target_path`, reset `media_target_placed = 0`, mark plan `'ABORTED'`, and abort! Once both succeed, verify hashes, unlink `current_path`/`xmp_source_path`, then atomically update `staging_journal` (setting `current_path = target_path`, `xmp_source_path = xmp_target_path`, `target_path = NULL`, `xmp_target_path = NULL`, `media_target_placed = 0` when `NEEDS_DATE`; or committing `QUARANTINED` / `ARCHIVED` + `archive_items` upsert [`ON CONFLICT(path) DO UPDATE`, setting `xmp_sha256 = original_xmp_sha256` ONLY when `xmp_target_path` is inside `<ARCHIVE_ROOT>`, else `NULL`] + `folder_cursors` + `index_version += 1`).
3. **Staged Metadata Write Path:**
   - Self-contained media: copy `current_path` → `.tmp_staging/<item_id>.<ext>`, run `exiftool -overwrite_original`, delete `*_original`/`*_exiftool_tmp`, compute `post_edit_sha256`, commit `STAGED_METADATA_WRITTEN`. (On `.png`/`.3gp` `DEC-030` unsupported tag: leave media untouched, remove the aborted `.tmp_staging/<item_id>.<ext>` temp copy immediately, set `post_edit_sha256 = NULL`, `staged_tmp_path = NULL`, compute archived `<canonical_stem>.<ext>.xmp` path, verify its non-existence [`FileExistsError` → abort under `DEC-037`], copy incoming `xmp_source_path` into `.tmp_staging/<item_id>.<ext>.xmp` if present [preserving existing tags like `XMP:Rating`] else create new `.xmp`, run `exiftool -overwrite_original` with explicit TZ offset for `.3gp`, compute `post_edit_xmp_sha256`, and update `xmp_target_path = <canonical_stem>.<ext>.xmp` + `staged_xmp_tmp_path` in `STAGED_METADATA_WRITTEN`.)
   - Non-mutated (`RAW`, `.avi`, `.mpg`, `.mpeg`): `staged_tmp_path = NULL`, copy incoming `xmp_source_path` or create `.tmp_staging/<item_id>.<ext>.xmp`, run `exiftool` strictly on `.xmp`, compute `post_edit_xmp_sha256`, commit `STAGED_METADATA_WRITTEN`.
4. **Move Staged Artifacts:** Pre-check non-existence of both destinations; set `media_target_placed = 1` and move media FIRST (`staged_tmp_path` or `current_path` → `target_path`), `.xmp` SECOND (`staged_xmp_tmp_path` or `xmp_source_path` → `xmp_target_path`). If `target_path` itself hits `DEC-037` `FileExistsError`, immediately reset `media_target_placed = 0`, mark plan `'ABORTED'`, and abort without touching the pre-existing destination file! If `xmp_target_path` hits `DEC-037` `FileExistsError` after `target_path` was placed, verify `sha256(target_path) == (post_edit_sha256 ?? original_sha256)` (and same `(st_dev, st_ino)` if on same volume as source used), unlink orphan `target_path`, reset `media_target_placed = 0`, mark plan `'ABORTED'`, and abort! Once both succeed, verify hashes, unlink `current_path`/`xmp_source_path`/staged files, then commit `ARCHIVED` + `archive_items` upsert (`ON CONFLICT(path) DO UPDATE`, setting `xmp_sha256 = COALESCE(post_edit_xmp_sha256, original_xmp_sha256)` ONLY when `xmp_target_path` is inside `<ARCHIVE_ROOT>`, else `NULL`) + `folder_cursors` + `index_version += 1` in one SQLite transaction.
5. **Single-File Corruption Isolation (`AUD-003`) vs Volume I/O Abort:**
   - On `FileCorruptedError` in Stage 8: (a) pre-seed `reserved_paths` with existing disk paths AND all remaining unexecuted destinations (including planned `_review/corrupted/` paths) from active `dry_run_plans`, compute disambiguated `_review/corrupted/` target(s) using `resolve_staging_path` (`NFC().casefold()`), and persist updated `target_path`/`xmp_target_path`/`planned_action = 'QUARANTINE'`/`media_target_placed = 1` in `staging_journal`; (b) move media FIRST + bound `.xmp` SECOND to `_review/corrupted/` and verify hashes; (c) unlink `current_path`, `xmp_source_path`, and `.tmp_staging` files **before** DB commit; (d) commit `QUARANTINED` (`media_target_placed = 0`), log error in `ExecutionResult`, and continue remaining items.
   - On `SystemIOError` (`ENOSPC`, `EACCES`, `EROFS`, `EIO`): mark `dry_run_plans.status = 'ABORTED'` and abort Stage 8 immediately without moving healthy items to `_review/corrupted/`.
6. **Post-Execution `_inbox/` Cleanup (`DEC-044`):** Strictly after `INBOX` Stage 8 finishes without abort, unlink queued OS junk (`.DS_Store`, `._*`, `Thumbs.db`), prune empty subdirectories inside `_inbox/` (never unlinking user files or non-agent `*.partial`), and mark `dry_run_plans.status = 'CONSUMED'`.

### 7.4 `Crash-Reconcile First` State Machine (`domain_rules.md §7`)

Executed under `.agent.lock` before every run (`index_archive`, `plan_*`, `execute_plan`, `reconcile`) in exact order:
- **Step 0 (`PLANNED` & Stale Plan Status):** Delete any uncommitted `PLANNED` rows left by an aborted planning run (never touching `NEEDS_DATE` rows), and mark any lingering `'EXECUTING'` `dry_run_plans` row as `'ABORTED'` after reconciliation.
- **Step 1 (`STAGED_METADATA_WRITTEN`):**
  - Expected media hash = `post_edit_sha256 ?? original_sha256`; expected `.xmp` target hash = `post_edit_xmp_sha256 ?? original_xmp_sha256`.
  - **1a. Hash mismatch branch (`AUD-002`):** If any existing destination (`target_path` or `xmp_target_path`) fails its expected hash check: check if untouched `current_path` (matching `original_sha256`) and optional `xmp_source_path` (matching `original_xmp_sha256`) still exist → if intact (prior `DEC-037` abort), **first check whether `target_path` was placed by this aborted transaction** (`media_target_placed == 1` and `sha256(target_path) == expected_media_hash`, plus same `(st_dev, st_ino)` on same volume when available) and unlink that orphan `target_path` so `<ARCHIVE_ROOT>` is never polluted; then unlink `.tmp_staging` artifacts and execute `rollback_snapshot` restore (restoring `original_xmp_sha256`, clearing `post_edit_sha256`/`post_edit_xmp_sha256`/`media_target_placed = 0`, or deleting row if `prior_execution_state IS NULL`); if source missing/altered, **abort with conflict alert**.
  - **1b. Valid-partial / missing-destination completion branch (`domain_rules.md §7`):** Preserve any destination (`target_path` or `xmp_target_path`) that ALREADY exists on disk with its valid expected hash (crash between media move and `.xmp` move, or before `unlink` / commit); move **only** missing destinations via `Non-Overwriting Move Primitive` (`target_path` FIRST if missing from `staged_tmp_path ?? current_path`, then `xmp_target_path` SECOND if missing from `staged_xmp_tmp_path ?? xmp_source_path`) and verify hashes. Once all planned targets exist on disk and match expected hashes, unlink remaining `current_path` / `xmp_source_path` / `.tmp_staging` artifacts, and commit `ARCHIVED` (+ `archive_items` upsert setting `xmp_sha256 = COALESCE(post_edit_xmp_sha256, original_xmp_sha256)` ONLY when `xmp_target_path` is inside `<ARCHIVE_ROOT>`, else `NULL`; `folder_cursors`; `index_version += 1`) or `QUARANTINED` / `NEEDS_DATE` (`media_target_placed = 0`).
- **Step 2 (`PRE_HASH_SAVED`, both `MEDIA` and `STANDALONE_XMP`):**
  - If destination hash mismatches (`AUD-002`): run same intact-source check (`current_path` vs `original_sha256`, optional `xmp_source_path` vs `original_xmp_sha256`) → if intact, unlink any orphan `target_path` placed by this row (`media_target_placed == 1` and matching `original_sha256`, plus same `(st_dev, st_ino)` on same volume) and safely restore `rollback_snapshot` (or delete row if `prior_execution_state IS NULL`); else conflict alert.
  - If `target_path` exists matching `original_sha256`: complete missing `xmp_target_path` move (`original_xmp_sha256`), unlink leftover sources, commit `ARCHIVED` (if `ARCHIVE`, setting `archive_items.xmp_sha256 = original_xmp_sha256` ONLY when `xmp_target_path` is inside `<ARCHIVE_ROOT>`, else `NULL`) or update `current_path`/`xmp_source_path` (clearing `target_*`, `media_target_placed = 0`) and commit `QUARANTINED` / `NEEDS_DATE`.
  - If `target_path` missing: if clean verified `xmp_target_path` exists without media, move it back to `xmp_source_path`; then roll row back via `rollback_snapshot` (restore `NEEDS_DATE` fields & clear `target_*`/`plan_token`/`media_target_placed = 0` if `prior_execution_state == 'NEEDS_DATE'`, else delete row).
- **Step 3 (Orphan Temp Cleanup — strictly AFTER Steps 1–2):** Unlink unreferenced files in `<STAGING_ROOT>/.tmp_staging/*` and `.__agent_<uuid>.partial` inside `<STAGING_ROOT>` and `<ARCHIVE_ROOT>`, never touching non-agent `*.partial` (`DEC-044`).

---

## 8. Guardrails, Preference Memory & M1.2 Agent Architecture

### 8.1 Preference Memory Clamp Bounds (`DEC-036`, `DEC-042`, `DEC-050`)

| Key | Default | Clamp `[min, max]` | Validation Behavior |
| :--- | :---: | :---: | :--- |
| `blur_laplacian_threshold` | `100.0` | `[30.0, 250.0]` | Fail-fast `PolicyError` on write; defensive `clamp` on DB read |
| `exposure_clip_ratio` | `0.85` | `[0.70, 0.95]` | Fail-fast `PolicyError` on write; defensive `clamp` on DB read |
| `variant_similarity_threshold` | `0.90` | `[0.80, 0.96]` | Fail-fast `PolicyError` on write; defensive `clamp` on DB read |
| `burst_similarity_threshold` | `0.92` | `[0.82, 0.97]` | Fail-fast `PolicyError` on write; defensive `clamp` on DB read |

### 8.2 M1.2 Agent Tool Surface (`DEC-050`)
Exposed to local LLM orchestrator strictly via `PhotoLibraryCore`:
- Read/Plan tools: `index_archive`, `plan_inbox_ingest`, `list_needs_date`, `plan_needs_date_resolution`, `get_preferences`.
- Confirmation-Gated Mutation tools:
  - `execute_plan(plan_token)` — UI/CLI pauses for explicit user approval of `DryRunPlan` before invoking.
  - `set_preference(key, value)` / `reset_preference(key | all)` — returns `PendingPreferenceChange`; UI/CLI pauses for explicit user confirmation before `commit_preference_change(..., actor="agent_confirmed")`.
- **Forbidden:** Any delete/unlink/raw-shell/arbitrary-write tool; any preference override bypassing `_review/*` quarantine rules (`DEC-032`).

---

## 9. Isolated Sandbox, Public-Repo Security & CI Pipeline

### 9.1 Isolated `sandbox/` Layout (Gitignored)
- `sandbox/archive/` — Simulated `<ARCHIVE_ROOT>` (50–200 representative files + canonical folders + legacy paths).
- `sandbox/staging/` — Separate sibling `<STAGING_ROOT>` (`_inbox/`, `_needs_date/`, `_review/*`, `.tmp_staging/`, `.agent.lock`).
- `sandbox/data/` — SQLite `library.db` + WAL files.
- `sandbox/eval_dataset/` — M1.2 labeled curation benchmark (`labels.json` + anonymized/synthetic evaluation media).

### 9.2 Public-Repository Security & Code DoD
Because `photo-library-agent` is a **Public** GitHub repository:
1. **Zero Personal Artifacts Rule:** `.gitignore` ignores `sandbox/`, `photo_sandbox/`, `*.db`/`*.db-wal`/`*.db-shm`/`*.db-journal`/`*.sqlite*`, `.agent.lock`, `.tmp_staging/`, `.__agent_*.partial`, `.env*`, and all 18 media extensions + `.xmp`/`.aae` (lowercase & uppercase). Automated `tests/` generate all test images/metadata/sidecars programmatically in `tmp_path` (`tests/fixtures/` holds Python factories only, zero binary photos).
2. **Code DoD per PR:** `ruff format --check` + `ruff check` + `mypy --strict` + `pytest` + security/hygiene scan (verify no tracked media/db/secret tokens).
3. **GitHub Actions CI & Local M1 Gate (`.github/workflows/ci.yml`, `macos-ci.yml`, `scripts/local_verify.sh`):**
   - **PR/Push Gate (`linux-ci` on `ubuntu-latest` in `ci.yml`):** Installs `uv`, `libimage-exiftool-perl` (distro apt version), `ffmpeg` (`ffmpeg`/`ffprobe`), and `e2fsprogs`; logs `exiftool -ver` and `ffmpeg -version`; runs `ruff`, `mypy --strict`, full `pytest` suite, **kernel-level case-insensitive APFS-parity tests on loopback `ext4 -O casefold` (`chattr +F`)**, and tracked-file privacy/secret guard check.
   - **Non-Blocking macOS CI (`macos-ci` on `macos-15` in `macos-ci.yml`):** Runs on `workflow_dispatch`, off-peak nightly `schedule`, and `v*` release tags (decoupled from PR/main blocking due to GitHub hosted macOS ARM64 queue capacity timeouts); installs `uv`, `exiftool` (`>= 13.59`), and `ffmpeg` via Homebrew and runs full `pytest` + `privacy_check.py`.
   - **Authoritative Local M1 Verification Gate (`./scripts/local_verify.sh`):** Runs natively on Apple Silicon macOS (`APFS`, Unicode NFD/NFC Ukrainian month names `01 Січень`..`12 Грудень`, `fcntl.flock`, `pillow-heif`, `exiftool`, `ffmpeg`) before PR/release merge.
   - **M1.2 Runtime Configuration Envvars:** `PLA_VLM_URL` (default `http://127.0.0.1:11434`, strict loopback-only), `PLA_VLM_MODEL` (provisional default `qwen3-vl:2b`, pending `EVALS.md §4.3`), `PLA_VLM_ENABLED` (default enabled), and `RuntimeConfig.vlm_timeout_sec` (`30.0s`).
