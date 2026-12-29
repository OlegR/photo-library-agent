# Architecture Diagrams & Visual Guide (`DIAGRAMS.md`)

Візуальна карта архітектури **Phase 2** для швидкого огляду контурів агента, модулів та інтеграцій перед аудитом і стартом **Milestone 1.1**.

> **Bidirectional Sync Rule (`GEMINI.md`):** Цей файл синхронізується з [TECH_SPEC.md](TECH_SPEC.md), [ADR-001..005](adr/ADR-001-sqlite-library-index-and-journal.md) та [EVALS.md](EVALS.md) в обох напрямках. Будь-яка зміна в `TECH_SPEC.md`/`adr/` оновлює діаграми тут, і навпаки — правки в діаграмах переносяться до текстової специфікації та перевіряються `audit-architecture`.

---

## 0. System Contours, Module Boundaries & External Integrations

Найголовніша карта **контурів**: що працює всередині Python-процесу (`<= 1.5 GB RSS`), які модулі існують усередині нього, і через які адаптери відбувається взаємодія із зовнішніми процесами, базою даних, файловою системою та Google Photos.

```mermaid
flowchart LR
    USER["User / Terminal"]
    GPHOTOS["Google Photos Sync (External Cloud Watch)"]

    subgraph PY["Python Process Contour (<= 1.5 GB RSS, Python >= 3.12)"]
        UI["UI Contour: cli/ (Typer + Rich --json)"]
        AG["Agent Contour M1.2: agent/ (AgentExecutor, ZERO delete tools)"]
        CORE["Core API Contour: core.py (PhotoLibraryCore + contracts.py DTOs)"]
        GRD["Guardrails & Errors Contour: guardrails/ + errors.py (Sandbox, flock, StalenessGuard, PolicyError..VolumeIOError)"]
        ENG["Pipeline Contour: pipeline/ (Stages 1-7b Planner, Stage 8 Tx, CrashReconcile)"]
        TLS["Tools Facade Contour: tools/ (Adapters & Ports Only)"]
    end

    subgraph EXT_PROC["External Local Process Integrations (macOS arm64)"]
        EXIF["ExifTool Daemon (-stay_open True 13.68+)"]
        FFM["FFmpeg / FFprobe (M1.2 Video Keyframes)"]
        OLLAMA["Ollama Daemon (127.0.0.1:11434 loopback, default gemma3:4b Q4 ~3.4 GB, unloaded on index)"]
    end

    subgraph STORAGE["Local Storage & Sync Contours (APFS)"]
        DB["SQLite WAL DB (auto OS app-data DATA_ROOT/library.db or --data-dir, ~32 MB cache)"]
        STG["STAGING_ROOT / --incoming Unsynced (_inbox, _needs_date, _review, .tmp_staging, .agent.lock)"]
        ARCH["ARCHIVE_ROOT / --library Synced (Read-Only index + non-overwriting Stage 8 commit)"]
    end

    USER -->|"CLI commands / confirmation"| UI
    USER -->|"Natural language M1.2"| AG
    UI --> CORE
    AG -->|"Typed Core calls only"| CORE
    CORE --> GRD
    CORE --> ENG
    ENG --> TLS
    AG -->|"chat_with_tools (LocalModelProvider M1.2)"| TLS
    TLS -->|"stdin/stdout pipe"| EXIF
    TLS -->|"subprocess M1.2"| FFM
    TLS -->|"Loopback HTTP (no external net)"| OLLAMA
    TLS -->|"sqlite3 BEGIN IMMEDIATE"| DB
    TLS -->|"Atomic os.link / unlink"| STG
    TLS -->|"ReadOnlyArchiveFS + append-only Stage 8"| ARCH
    ARCH -. "Auto-synced (clean media only)" .-> GPHOTOS
```

---

## 1. Use-Case & Interaction Diagram (Актори, цілі та зв’язки `«include»` / `«extend»`)

> Ця діаграма показує **лише поведінку і взаємодію** (без бібліотек і модулів — вони у §0 і §2): які задачі запускає користувач або M1.2-асистент, як `_needs_date/` повторно проходить через ту саму фільтрацію (`«include»`), як **M1.2 AI** розширює **M1.1** (`«extend»`), і в якій точці дані бачить **Google Photos**.

```mermaid
flowchart LR
    OWNER["Owner (CLI / Terminal)"]
    AGENT["M1.2 AI Assistant (Natural-Language Chat)"]
    GPHOTOS["Google Photos Auto-Sync (External Watch)"]

    subgraph SYS["Photo Library Organizer Agent - System Boundary"]
        direction LR
        subgraph ENTRY["Primary User Goals"]
            UC_CFG(["Setup Profile & Auto data_dir CR-002"])
            UC_IDX(["UC-10: Index Archive Read-Only"])
            UC_ING(["UC-01: Ingest _inbox Batch"])
            UC_TRI(["UC-07/09: Resolve _needs_date Triage incl. --use-mtime"])
            UC_REC(["UC-11: Crash-Reconcile Batch"])
            UC_PRF(["UC-13: Tune & Reset Thresholds"])
        end

        subgraph SHARED["Shared Core Workflows & Safety Gates"]
            UC_FLT(["UC-02/03/06: Deduplicate & Filter Clutter/Companions"])
            UC_DRY(["UC-11: Preview DryRunPlan & Check Staleness"])
            UC_POL(["UC-12: Enforce Guardrails & Confirm Mutation"])
            UC_ARC(["UC-07/09: Write Metadata & Commit to Archive"])
        end

        subgraph AI_EXT["M1.2 Optional AI Extensions"]
            UC_AIC(["UC-04/05: AI Bursts, Variants & Low-Quality"])
            UC_AIO(["UC-07: AI Daytime-to-Evening Ordering"])
        end

        subgraph LATER["Deferred Outside Phase 1"]
            UC_P2(["Phase 2: Legacy 100k Cleanup & Batch Undo UC-08"])
            UC_P3(["Phase 3: Local Semantic Search"])
        end
    end

    OWNER --> UC_CFG
    OWNER --> UC_IDX
    OWNER --> UC_ING
    OWNER --> UC_TRI
    OWNER --> UC_REC
    OWNER --> UC_PRF
    OWNER -. "delegates via chat" .-> AGENT

    AGENT --> UC_IDX
    AGENT --> UC_ING
    AGENT --> UC_TRI
    AGENT --> UC_PRF

    UC_ING -. "«include»" .-> UC_FLT
    UC_ING -. "«include»" .-> UC_DRY
    UC_ING -. "«include»" .-> UC_ARC

    UC_TRI -. "«include» re-entry" .-> UC_FLT
    UC_TRI -. "«include»" .-> UC_DRY
    UC_TRI -. "«include»" .-> UC_ARC

    UC_DRY -. "«include»" .-> UC_POL
    UC_PRF -. "«include»" .-> UC_POL

    UC_AIC -. "«extend M1.2»" .-> UC_FLT
    UC_AIO -. "«extend M1.2»" .-> UC_ARC

    UC_ARC ==>|"Only approved clean media"| GPHOTOS
```

---

## 2. Layered System Architecture & Tech Stack (`DEC-002`, `ADR-001..005`)

```mermaid
flowchart TD
    subgraph L1["Layer 1: UI / Interface"]
        CLI["Typer + Rich CLI (photo-agent --json)"]
        WEB["Future Web UI / App (Phase 2+ via Core API)"]
    end

    subgraph L2["Layer 2: Agent Orchestrator (M1.2 Only)"]
        AGENT["AgentExecutor (ReAct Tool Loop, ZERO delete tools)"]
    end

    subgraph L3["Layer 3: Core Facade, Guardrails & Shared Errors (ADR-003)"]
        CORE["PhotoLibraryCore (core.py facade + contracts.py DTOs)"]
        GUARD["GuardrailsPolicy (PathSandbox, flock, StalenessGuard 24h)"]
        ERR["Shared Errors Leaf (errors.py: PolicyError, LockBusyError, PlanStaleError, ConflictAbortError, ExternalToolError, VolumeIOError)"]
    end

    subgraph L4["Layer 4: Deterministic & AI Pipeline"]
        PIPE["Pipeline Planner (Stages 1-7b Read-Only)"]
        TX["StagingTxManager (Stage 8 Atomic Executor)"]
        RECON["CrashReconcileService (Steps 0-3 Recovery First)"]
    end

    subgraph L5["Layer 5: Tools Facade & Local Backends"]
        MAGIC["MagicBytesInspector (4 KB Pure-Python Prefilter)"]
        EXIF["ExifToolBatchAdapter (1 persistent -stay_open True 13.68+)"]
        DEC["MediaDecoder & Metrics (Pillow + pillow-heif + rawpy + [M1.2] NumPy)"]
        TZ["Video & TZ Tools (timezonefinder offline + [M1.2] FFmpeg/FFprobe)"]
        VLM["LocalModelProvider ([M1.2] Ollama 127.0.0.1 loopback, 2B-4B Q4)"]
        DB["LibraryDB (stdlib sqlite3 + WAL, 32MB cache)"]
        FS["AtomicFS & ReadOnlyArchiveFS (os.link/unlink + __agent_uuid.partial)"]
    end

    CLI --> CORE
    CLI --> GUARD
    CLI --> ERR
    WEB --> CORE
    CLI --> AGENT
    AGENT --> CORE
    AGENT --> GUARD
    AGENT --> ERR
    CORE --> GUARD
    CORE --> ERR
    CORE --> PIPE
    CORE --> TX
    CORE --> RECON
    GUARD --> DB
    PIPE --> MAGIC
    PIPE --> EXIF
    PIPE --> DEC
    PIPE --> TZ
    PIPE --> VLM
    PIPE --> DB
    PIPE --> FS
    TX --> EXIF
    TX --> DB
    TX --> FS
    RECON --> DB
    RECON --> FS
    AGENT --> VLM
```

---

## 3. Class Diagram & Architectural Patterns (`ADR-001`..`ADR-005`)

- **Facade (`PhotoLibraryCore`):** єдина типізована точка входу для `CLI`, `M1.2 Agent` і майбутнього GUI.
- **Capability Proxy (`ReadOnlyArchiveFS` / `GuardrailsPolicy`):** структурна заборона запису/видалення в `<ARCHIVE_ROOT>` і блокування виходу за пісочницю.
- **Command / Snapshot (`DryRunPlan`):** незмінний план із `TTL = 24h` і перевіркою `source_scope`.
- **Unit of Work (`StagingTxManager`):** двоетапне збереження через `.tmp_staging` + єдиний SQLite коміт.
- **Strategy / Adapter (`LocalModelProvider`, `ExifToolBatchAdapter`):** ізоляція зовнішніх бінарників і моделей.
- **Data Store (`LibraryDB`):** єдиний компактний SQLite-модуль (`db/store.py` + `transaction()` `BEGIN IMMEDIATE`) замість зайвої фрагментації на 5 окремих класів.

```mermaid
classDiagram
    class TyperCLI {
        +setup_CR002(library, incoming, data_dir, profile, tz, clear_tz, yes, json)
        +config_show_CR002(json)
        +reconcile()
        +index() "[M1.2: --backfill-phash]"
        +ingest(tz, yes, json)
        +apply(plan_token)
        +needs_date_list(filter)
        +needs_date_resolve(filter, action_incl_use_mtime, confirm_pre_1995, tz, yes, json)
        +prefs_show_M12(json)
        +prefs_set_M12(key, value, json)
        +prefs_reset_M12(key_or_all, json)
        +chat_M12(tz, model)
    }

    class AgentExecutor {
        <<OrchestratorM12>>
        -core: PhotoLibraryCore
        -model_provider: LocalModelProvider
        +run_turn(user_message) AgentTurnResult
        +unload_model() void
    }

    class PhotoLibraryCore {
        <<Facade>>
        -guardrails: GuardrailsPolicy
        -reconciler: CrashReconcileService
        -tx_manager: StagingTxManager
        -db: LibraryDB
        -vlm_provider: LocalModelProvider?
        -archive_fs: ReadOnlyArchiveFS
        +reconcile(on_progress) ReconcileReport
        +index_archive(on_progress, backfill_phash) IndexStats
        +plan_inbox_ingest(batch_tz, on_progress) DryRunPlan
        +list_needs_date(filter, on_progress) NeedsDateBatch
        +plan_needs_date_resolution(sel, res, batch_tz, on_progress) DryRunPlan
        +get_pending_dry_run_plan(plan_token) DryRunPlan?
        +execute_plan(plan_token, on_progress) ExecutionResult
        +get_preferences_M12() PreferenceSnapshot
        +propose_preference_change_M12(key, val, reset) PendingPreferenceChange
        +cancel_preference_change_M12(proposal_token) void
        +commit_preference_change_M12(token, actor) PreferenceSnapshot
    }

    class GuardrailsPolicy {
        <<PolicyProxy>>
        +validate_roots_non_overlap()
        +acquire_flock() FileLock
        +verify_and_lock_plan(db, plan_token, now) DryRunPlan
        +validate_preference_write(key, value) tuple
        +clamp_preference_value(key, value) float
        +resolve_preference_snapshot(rows) PreferenceSnapshot
        +validate_loopback_vlm_url(raw_url) str
    }

    class DryRunPlan {
        <<CommandSnapshot>>
        +plan_token: str
        +expires_at: datetime
        +index_version: int
        +mode: str
        +source_scope: list
        +archive_actions: list
        +review_actions: list
        +needs_date_actions: list
    }

    class PipelinePlanner {
        <<PurePlannerFunctions>>
        +plan_inbox(tz) DryRunPlan
        +plan_reentry(batch, res) DryRunPlan
    }

    class StagingTxManager {
        <<UnitOfWorkStage8>>
        +execute(plan) ExecutionResult
        -staged_exif_write(item)
        -isolate_corrupt(item)
    }

    class CrashReconcileService {
        <<RecoveryFirst>>
        +reconcile_all() ReconcileReport
    }

    class LocalModelProvider {
        <<StrategyInterfaceM12>>
        +classify_clutter(image_jpeg_b64, filename) ClutterClassification
        +pick_burst_keeper(frames) BurstKeeperChoice
        +assess_framing(image_jpeg_b64, filename) FramingAssessment
        +classify_day_bucket(image_jpeg_b64, filename) DayBucketClassification
        +chat_with_tools(messages, tools) ModelToolTurn
        +unload_model() void
    }

    class OllamaModelAdapter {
        <<LoopbackAdapterM12>>
        -base_url: str
        -model: str
        -timeout_sec: float
    }

    class ExifToolBatchAdapter {
        <<SingleStayOpenProcess>>
        -process: Popen
        +read_tags(path) dict
        +read_tags_batch(paths) tuple
        +write_tags_staged(staged_path, tags, is_xmp) void
        +extract_raw_preview(raw_path) bytes
        +extract_raw_previews_batch(paths, batch_size) tuple
    }

    class MagicBytesInspector {
        <<4KBPrefilter>>
        +check_magic_bytes(path) FormatKind
    }

    class MediaDecoder {
        <<PillowHeifNumPy>>
        +compute_pixel_hash_and_dims(path, include_phash) DecodedImageInfo
        +decode_pixel_hashes_batch(paths, include_phash, pool) dict
        +compute_phash_dct64_v1(path) DecodedPhashInfo
        +decode_phash_batch(paths, pool) dict
        +extract_raw_preview_and_phash(raw_path, exiftool) DecodedPhashInfo
        +extract_raw_previews_and_phashes_batch(raw_paths, exiftool) dict
        +open_decode_pool() Iterator
        +iter_hamming_similarity_chunks(queries, corpus, chunk_size) Iterator
        +chunked_hamming_similarity(queries, corpus, chunk_size) ndarray
        +compute_quality_metrics(path, is_raw, exiftool) QualityMetrics
        +compute_quality_metrics_from_rgb(rgb_img) QualityMetrics
        +encode_image_for_vlm(path, is_raw, exiftool, max_edge_px) str
        +encode_jpeg_bytes_for_vlm(data, source_label, max_edge_px) str
    }

    class VideoAdapter {
        <<FFmpegFFprobeM12>>
        +probe_duration_sec(video_path) float
        +extract_keyframes(video_path, max_frames) list
    }

    class ReadOnlyArchiveFS {
        <<ReadOnlyProxy>>
        +walk_archive() Iterator
        +open_rb(rel_path) BinaryIO
    }

    class AtomicFS {
        <<AtomicLinkPrimitive>>
        +link_no_overwrite(src, dst) Path
        +copy_to_staged(src, dst) str
        +move_no_overwrite(src, dst) void
        +unlink_if_exists(path) bool
    }

    class LibraryDB {
        <<SQLiteWALStore>>
        +transaction() ContextManager
        +upsert_archive_item(row)
        +load_archive_comparison_table() ArchiveComparisonTable
        +build_archive_comparison_table(items) ArchiveComparisonTable
        +list_archive_photo_paths_missing_phash() list
        +update_archive_perceptual_hashes_batch(updates) int
        +mark_archive_item_unreadable(path, error_note)
        +upsert_staging_journal(row)
        +list_needs_date_missing_phash() list
        +update_staging_journal_perceptual_hashes_batch(updates) int
        +list_approx_archive_items() list
        +get_folder_cursor(key)
        +save_dry_run_plan(plan)
        +reset_perceptual_hashes_for_algo(algo)
        +list_preference_rows()
        +upsert_preference_row(key, value, updated_by)
        +delete_preference_row(key) bool
        +clear_preference_rows() int
    }

    TyperCLI --> PhotoLibraryCore
    AgentExecutor --> PhotoLibraryCore
    AgentExecutor --> LocalModelProvider
    PhotoLibraryCore *-- GuardrailsPolicy
    PhotoLibraryCore --> PipelinePlanner
    PhotoLibraryCore *-- StagingTxManager
    PhotoLibraryCore *-- CrashReconcileService
    PhotoLibraryCore --> LibraryDB
    PhotoLibraryCore ..> DryRunPlan
    OllamaModelAdapter ..|> LocalModelProvider
    PipelinePlanner --> MagicBytesInspector
    PipelinePlanner --> ExifToolBatchAdapter
    PipelinePlanner --> MediaDecoder
    PipelinePlanner --> VideoAdapter
    PipelinePlanner --> LocalModelProvider
    PipelinePlanner --> ReadOnlyArchiveFS
    PipelinePlanner --> LibraryDB
    StagingTxManager --> ExifToolBatchAdapter
    StagingTxManager --> AtomicFS
    StagingTxManager --> LibraryDB
    CrashReconcileService --> AtomicFS
    CrashReconcileService --> LibraryDB
```

---

## 4. Pipeline Flow: Stages 1–8 & Multi-Label Priority (`TECH_SPEC §6`)

```mermaid
flowchart TD
    SRC_INBOX["_inbox/ Batch"] --> S1["Stage 1: Hygiene & Magic-Bytes (Pure Python + XML Guard -> .xmp Binding)"]
    SRC_ND["NeedsDateBatch Re-Entry (DEC-053)"] --> S2
    S1 -->|"0-byte / corrupt header / bad XML"| RCORR["_review/corrupted/"]
    S1 -->|"Excluded / Mismatched ext DEC-046 / .aae"| RUNSUP["_review/unsupported/"]
    S1 -->|"Valid media + bound .xmp"| S2["Stage 2: Byte & Pixel Dedup (SHA-256 + pixel_hash_v1 vs ARCHIVE & Batch)"]
    S2 -->|"Duplicate"| RDUP["_review/duplicates/"]
    S2 --> S3["Stage 3: Clutter Filter (M1.1 OS Tags/PNG Dims + M1.2 VLM + Cascade)"]
    S3 -->|"Screenshot / Receipt / Meme + Companion"| RSCR["_review/screenshots/"]
    S3 --> S4["Stage 4: Companions (Live .mov + RAW+JPEG + DEC-045 Inherit)"]
    S4 -->|"Paired RAW / Live .mov"| RVAR["_review/variants/"]
    S4 -->|"INBOX: Dates + Tier 1/2"| S5["Stage 5: Dates, TZ & Anomalies (ExifTool + timezonefinder + Tier 1/2 Checks)"]
    S4 -->|"NeedsDateBatch skip Tier 2"| S5A
    S5 --> S5A["Stage 5a: Batch vs remaining _needs_date Dedup (Clean incoming wins DEC-034)"]
    S5A -->|"Loser"| RDUP
    S5A -->|"Tier 1 or Tier 2 Anomaly (INBOX)"| S5B["Stage 5b (M1.2 INBOX only): Tier 1/2 vs Archive/_needs_date Variants"]
    S5B -->|"Lost to Archive / _needs_date"| RVAR
    S5B -->|"Surviving Tier 1/2 items"| S6B
    S5A -->|"Clean Dated Item"| S6A["Stage 6a (M1.2): Intra-Batch Bursts (<= 5s, phash >= 0.92)"]
    S5A -->|"manual_mtime / approx (skip 6a)"| S6B
    S6A --> S6B["Stage 6b (M1.2): Symmetric Global Variants (phash >= 0.90, exempts archived RAW DEC-051)"]
    S6B -->|"Lost to higher-res / Archive"| RVAR
    S6B -->|"Surviving Tier 1/2 items"| RND["_needs_date/ (NeedsDateBatch)"]
    S6B -->|"Surviving Dated Items"| S6C["Stage 6c (M1.2): Burst Keeper (VLM + Laplacian/Rec.601 fallback)"]
    S6C -->|"Non-keeper N-1 frames"| RBUR["_review/bursts/"]
    S6C --> S7["Stage 7 (M1.2): Low Quality (Blur/Exposure/Bad Framing, RAW >= 1024px DEC-049)"]
    S7 -->|"Blurry / Clipped / Bad Framing"| RLOW["_review/low_quality/"]
    S7 --> S7B["Stage 7b: Final Naming & approx Cursors (Collision _01, day_approx DEC-022, DEC-027)"]
    S7B --> S8["Stage 8: DryRunPlan Preview -> User Approval -> Atomic Execute"]
    S8 --> ARCH["ARCHIVE_ROOT (Google Photos Synced)"]
```

---

## 5. Sequence Diagram: Safe Ingestion & `DryRunPlan` Lifecycle (`TECH_SPEC §7`)

```mermaid
sequenceDiagram
    actor U as User (CLI)
    participant Core as PhotoLibraryCore
    participant Guard as GuardrailsPolicy
    participant Rec as CrashReconcile
    participant Pipe as Pipeline (Stages 1-7b)
    participant Tools as ExifTool / Pillow / Ollama
    participant DB as SQLite (WAL)
    participant Tx as Stage 8 TxManager

    U->>Core: photo-agent ingest --tz +02:00
    Core->>Guard: acquire .agent.lock (flock)
    Core->>Rec: run Crash-Reconcile First (Steps 0-3)
    Rec->>DB: prune PLANNED / finish or rollback interrupted rows
    Core->>Pipe: execute Read-Only Stages 1..7b
    Pipe->>Tools: inspect magic-bytes, read tags, compute hashes, optional M1.2 VLM
    Pipe->>DB: read archive_items & folder_cursors (Read-Only)
    Core->>DB: save DryRunPlan (plan_token, TTL 24h, source_scope, PENDING)
    Core->>Guard: release .agent.lock (awaiting human confirmation)
    Core-->>U: print DryRunPlan summary & warnings

    U->>Core: confirm execution (plan_token)
    Core->>Guard: re-acquire .agent.lock (flock)
    Core->>Rec: run Crash-Reconcile First (Steps 0-3)
    Guard->>DB: atomic PENDING -> EXECUTING (check TTL & index_version)
    Guard->>Guard: verify source_scope (size, mtime_ns) + target non-existence
    Core->>Tx: execute(plan)
    Tx->>DB: insert/update staging_journal (PRE_HASH_SAVED + rollback_snapshot + original_xmp_sha256)

    alt Staged Metadata Write needed (filename_parsed / approx / TZ / .avi XMP)
        Tx->>Tools: copy to .tmp_staging & run exiftool -overwrite_original
        Tx->>DB: commit STAGED_METADATA_WRITTEN (post_edit_sha256 / post_edit_xmp_sha256)
    end

    Tx->>DB: set media_target_placed = 1
    Tx->>Tx: move Media FIRST, .xmp SECOND (os.link / __agent_uuid.partial)
    Note over Tx: DEC-037 on target_path resets media_target_placed = 0; on xmp_target_path unlinks orphan target_path
    Tx->>Tx: verify target hashes -> unlink sources & .tmp_staging
    Tx->>DB: single TX: upsert archive_items + folder_cursors + index_version++ + ARCHIVED
    Tx->>Tx: unlink queued OS junk (.DS_Store, ._*, Thumbs.db) & empty _inbox dirs
    Tx->>DB: mark dry_run_plans.status = CONSUMED
    Core->>Guard: release .agent.lock
    Core-->>U: ExecutionResult (counts & errors)
```

---

## 6. State Machine: `staging_journal` & Crash Recovery (`TECH_SPEC §7.4`)

```mermaid
stateDiagram-v2
    [*] --> PRE_HASH_SAVED : Stage 8 Step 1 (INBOX batch)
    [*] --> PLANNED : Transient planning row only
    PLANNED --> [*] : Crash-Reconcile Step 0 (prune stale)
    PLANNED --> PRE_HASH_SAVED : Stage 8 Step 1

    PRE_HASH_SAVED --> STAGED_METADATA_WRITTEN : Staged Write (.tmp_staging exiftool or DEC-030 fallback)
    PRE_HASH_SAVED --> ARCHIVED : Direct Move OK → unlink → single TX commit
    PRE_HASH_SAVED --> QUARANTINED : Quarantine Move or AUD-003 Corrupt → unlink → commit
    PRE_HASH_SAVED --> NEEDS_DATE : NeedsDate Move → unlink → commit

    STAGED_METADATA_WRITTEN --> ARCHIVED : Move media+XMP → verify hash → unlink → TX commit
    STAGED_METADATA_WRITTEN --> QUARANTINED : AUD-003 FileCorruptedError → move _review/corrupted → unlink → commit

    PRE_HASH_SAVED --> ROLLBACK_RECOVERY : Crash or DEC-037 FileExistsError (Step 2)
    STAGED_METADATA_WRITTEN --> ROLLBACK_RECOVERY : Crash or DEC-037 mismatch w/ intact source (Step 1 AUD-002)

    ROLLBACK_RECOVERY --> NEEDS_DATE : Unlink orphan target_path (if placed) & restore rollback_snapshot
    ROLLBACK_RECOVERY --> [*] : Unlink orphan target_path (if placed) & delete INBOX row

    NEEDS_DATE --> PRE_HASH_SAVED : NeedsDateBatch re-entry approved (save rollback_snapshot)
    ARCHIVED --> [*]
    QUARANTINED --> [*]
```

---

## 7. SQLite Database Schema ER Diagram (`ADR-001`, `TECH_SPEC §4.2`)

```mermaid
erDiagram
    INDEX_METADATA {
        int id PK "Always 1"
        int schema_version "v1 -> v2 M1.2"
        int index_version "Monotonic counter for StalenessGuard"
        text perceptual_hash_algo_version "phash_dct64_v1"
        text last_scan_at
    }

    ARCHIVE_ITEMS {
        int id PK
        text path UK "Relative POSIX NFC path"
        text media_type "photo or video"
        text format_ext
        int size
        int mtime "mtime_ns"
        int width
        int height
        text exif_make
        text exif_model
        int is_unreadable
        text error_note
        text original_sha256 "Indexed byte_exact"
        text post_edit_sha256 "Indexed"
        text xmp_sha256 "NULL if no archived .xmp"
        text pixel_hash "Indexed pixel_hash_v1"
        int perceptual_hash "M1.2 64-bit phash_dct64_v1"
        int exif_completeness_score "0 to 5 EXIF quality score"
        text content_identifier "Live Photo link"
        text date_precision "exact, filename_parsed, shifted_clock, day_approx, month_approx, year_approx, legacy_unparsed"
        text date_source "incl. manual_mtime in v2"
        text approx_bucket
        text resolved_timestamp
        int counter_seq
    }

    FOLDER_CURSORS {
        text folder_key PK "YYYY or YYYY-MM"
        text anchor_date "YYYY-MM-DD"
        text anchor_time "HH:MM:SS"
        int max_counter_seq "Monotonic counter >= max existing"
    }

    DRY_RUN_PLANS {
        text plan_token PK "Single-use UUID"
        text created_at
        text expires_at "TTL 24h"
        text mode "INBOX or NEEDS_DATE_REENTRY"
        int index_version
        text source_scope_json "Scoped (path, size, mtime_ns)"
        text plan_payload_json
        text status "PENDING, EXECUTING, CONSUMED, EXPIRED, ABORTED"
    }

    STAGING_JOURNAL {
        text item_id PK "UUIDv4"
        text item_type "MEDIA or STANDALONE_XMP"
        text needs_date_batch_id
        text current_path
        int file_size
        text staged_tmp_path
        text staged_xmp_tmp_path
        text target_path
        text xmp_source_path
        text xmp_target_path
        int media_target_placed "1 if Stage 8 placed target_path"
        text original_sha256
        text post_edit_sha256
        text original_xmp_sha256 "Pre-edit XMP hash"
        text post_edit_xmp_sha256 "Post-edit XMP hash"
        int exif_completeness_score "0 to 5 EXIF score"
        text prior_execution_state "NULL or NEEDS_DATE"
        text rollback_snapshot "JSON restore state"
        text execution_state "PLANNED to ARCHIVED"
        text planned_action "ARCHIVE, QUARANTINE, NEEDS_DATE"
        text plan_token FK
    }

    PREFERENCE_MEMORY {
        text key PK "M1.2 v2: blur, exposure, variant, burst"
        real value "Clamped within Guardrails [min, max]"
        text updated_at
        text updated_by "default, cli, agent_confirmed"
    }

    DRY_RUN_PLANS ||--o{ STAGING_JOURNAL : "tracks plan_token"
    STAGING_JOURNAL }o..o| ARCHIVE_ITEMS : "commits on ARCHIVED"
    STAGING_JOURNAL }o..o| FOLDER_CURSORS : "advances approx seq"
    INDEX_METADATA ||--o{ DRY_RUN_PLANS : "locks index_version"
```
