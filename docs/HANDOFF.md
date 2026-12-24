# Project Session Handoff & Conversation Directory

Living handoff entrypoint for transitioning between project phases without carrying noisy conversation history. Always read [GEMINI.md](../GEMINI.md) alongside this file at the start of a new conversation.

---

## 1. Conversation Registry (Лістинг діалогів проєкту)

| # | Назва діалогу / Фаза | Посилання | Короткий опис (1 речення) | Вкладка метрик |
| :--- | :--- | :--- | :--- | :--- |
| `D01` | Building First Photo Agent | [Building First Photo Agent](conversation://d3e7af46-2774-448f-8601-ad7d93b37de3) | Первинне обговорення ідеї, цілей та проєктування фото-агента. | `(pre-tracking)` |
| `D02` | Phase 1: Git Workflow & Business Requirements | [Phase 1: Business Requirements](conversation://337c54d5-a5e1-4758-a28a-fd29ef01f517) | Налаштовано GitHub Flow + `gh` CLI, Living Specs, аудит/стоп-правила, `Session Metrics` та завершено базлайнінг бізнес-вимог Phase 1 (`DEC-001`..`DEC-053`). | `D02_Business_Requirements` |
| `D03` | Phase 2: Architecture & Technical Design | [Phase 2: Architecture & Technical Design](conversation://8f9376e2-1a00-48a9-a4f3-9d29cb5fe7a1) | Спроєктовано архітектуру Phase 2 (`TECH_SPEC`, `ADR-001..005`, `DIAGRAMS`, `EVALS`), пройдено 2-етапний аудит і `Simplicity/YAGNI` та налаштовано `Privacy/Secret Guard`. | `D03_Architecture_TechSpec` |
| `D04` | Milestone 1.1: Deterministic Ingestion Core | [Milestone 1.1: Deterministic Ingestion Core](conversation://21ba7f17-3699-4627-960e-11cf6ec7be38) | Реалізовано детерміноване ядро M1.1 (Walking Skeleton, CI, Stages 1-7b, Crash-Reconcile, 3-агентні аудити, 100k NFR-1 бенчмарк, USER_GUIDE.md) та очищено історію Git від PII. | `D04_Milestone_1_1` |

*Повна статистика часу та токенів по діалогах зберігається поза Git у Google-таблиці `Photo Library Agent - Session Metrics` (`1bo_8JGebNFm5vpbEcFY7cPXtqnC9oi61sEODIzp8SUA`).*

---

## 2. Current Handoff Snapshot

- **Status:** `Milestone 1.1 COMPLETED & MERGED to main (Ready for Milestone 1.2: Intelligence, Video & ReAct Agent)`
- **Git State:** Уся кодова база M1.1, тести, посібник користувача (`docs/USER_GUIDE.md`), оновлення Stage D для `audit-code` та очищена через `git-filter-repo` історія без персонального email/`hostname` інтегровані в `main` (PR `#4`, `#5`, `#6` змерджені через Squash; фінальне оновлення цього `HANDOFF.md` додається фінальним PR фази M1.1). Локальна папка `sandbox/` (`~473 MB`, включно із синтетичним 100k датасетом `sandbox/nfr1_100k/`) збережена на диску та ігнорується `.gitignore`.
- **Completed Deliverables:**
  - **Середовище та CI:** [pyproject.toml](../pyproject.toml) (`uv`, Python `3.14` у `.python-version`, `requires-python = ">=3.12"`, `ruff`, `mypy --strict`, `pytest`), [.github/workflows/ci.yml](../.github/workflows/ci.yml) (`Linux CI` + `macOS CI`) та [privacy-guard.yml](../.github/workflows/privacy-guard.yml).
  - **Ядро та інваріанти безпеки (`src/photo_library_agent/`):** `config.py`, `contracts.py`, `core.py` (`PhotoLibraryCore`), `errors.py` (exit codes `0`, `2`, `3`, `4`, `5`), `db/{schema.py,store.py}` (`LibraryDB` `schema_version = 1` у WAL/`BEGIN IMMEDIATE`), `guardrails/policy.py` (`GuardrailsPolicy`: non-overlapping non-symlink roots, `O_NOFOLLOW` `flock` `.agent.lock`, `DryRunPlan` 24h TTL / staleness guard).
  - **Інструменти (`tools/`):** `exiftool_adapter.py` (єдиний `-stay_open` процес), `magic_bytes.py` (`4 KB` префільтр на 18 медіарозширень + `10 MiB` `defusedxml`/XMP ліміт), `media_decoder.py` (`Pillow` + `pillow-heif` + `rawpy`), `fs_tx.py` (атомарні FS-транзакції).
  - **Детермінований пайплайн і CLI (`pipeline/`, `cli/app.py`):** `crash_reconcile.py` (`Crash-Reconcile First`), `planner.py`, `naming.py` (канонічні українські папки місяців `01 Січень..12 Грудень` та суфікси колізій/approx), `stage1_hygiene.py`, `stage2_dedup.py` (точні + `pixel_hash_v1`), `stage3_clutter.py` (скріншоти), `stage4_companions.py` (`Live .mov`, `RAW+JPEG/HEIC`, `DEC-045`), `stage5_dates.py` (Tier 1/2 аномалії, `timezonefinder`, `needs-date list/resolve` із 5 взаємовиключними діями), `stage8_execute.py`, та `cli/app.py` (`photo-agent reconcile/index/ingest/apply/needs-date`).
  - **Верифікація, документи та аудити:** unit + integration + architecture-fitness тести в `tests/unit/` і `tests/integration/`, Stage A + Stage B 3-агентні аудити (`.agents/skills/audit-code/`, також додано `Clean-Start Reproducibility & Docs Audit` до Stage D), натурний 100k `NFR-1` бенчмарк у `sandbox/nfr1_100k/` (первинний `index`: `605.81s` / `606.82s` real `<= 900s`, пік `406.3 MiB` RSS; інкрементальний `+50/-50`: `12.90s` / `13.42s` real `<= 30s`, пік `763.0 MiB` RSS), [USER_GUIDE.md](USER_GUIDE.md) та PII-очистка історії Git (`git-filter-repo`).
- **Mandatory Read Set (прочитати першими в новому діалозі):**
  1. [GEMINI.md](../GEMINI.md)
  2. [TECH_SPEC.md](architecture/TECH_SPEC.md)
  3. [DIAGRAMS.md](architecture/DIAGRAMS.md)
  4. [EVALS.md](architecture/EVALS.md)
  5. `docs/architecture/adr/` (`ADR-001`..`ADR-005`, передусім `ADR-003`, `ADR-004`, `ADR-005`)
  6. `docs/requirements/` (`decision_log.md`, `domain_rules.md`, `prd.md`, `use_cases.md` — як авторитетний L1-бейзлайн)
  7. [USER_GUIDE.md](USER_GUIDE.md) та поточний код `src/photo_library_agent/` (`core.py`, `contracts.py`, `config.py`, `db/schema.py`, `guardrails/policy.py`, `cli/app.py`)
- **Next Objective (`Milestone 1.2 — Intelligence, Video & ReAct Agent`):**
  1. **Середовище M1.2:** Додати підтримку `ffmpeg`/`ffprobe` локально та в `.github/workflows/ci.yml`, підготувати локальний loopback `Ollama` (`127.0.0.1`) із однією спільною 2B–4B Q4 мультимодальною моделлю відповідно до `ADR-005` та бюджету `8 GB RAM`.
  2. **БД v2, перцептивне хешування, відео та якість (`ADR-004`):** Додати forward-only міграцію `schema_version = 2` (`preference_memory`, тощо з `TECH_SPEC.md`), реалізувати `phash_dct64_v1` і backfill в `index_archive`, `tools/video_adapter.py`, `pipeline/stage6_variants_bursts.py` (`6a`/`6b`/`6c`), `pipeline/stage7_quality.py` (Laplacian `blur`, `exposure`, `bad_framing`), а також M1.2 розширення `stage3_clutter.py` та `stage4_companions.py`.
  3. **Безпечний ReAct-агент і локальний VLM (`ADR-003`, `ADR-005`):** Реалізувати `tools/vlm_provider.py` (`LocalModelProvider` + обов’язковий `unload_model()` із `keep_alive: "0"` перед `index_archive` та `Stage 1–2`) і `agent/` (`AgentExecutor`, `PendingPreferenceChange`, CLI-команди `prefs show/set/reset` та `chat`, структурне екранування неперевірених EXIF/XMP/імен файлів, без жодних delete/shell інструментів).
  4. **Evals, Аудити Stage C/D та фінальна документація:** Зібрати `sandbox/eval_dataset/` та `run_evals.py` (`EVALS.md §3` Precision/Recall/F1 + RAM telemetry), пройти 3-агентний аудит `.agents/skills/audit-code/` (Stage C AI Safety & 8 GB Coexistence + Stage D Supply-Chain, Lockfile, License & Clean-Start Docs Parity), оновити `README.md` і `docs/USER_GUIDE.md`.

---

## 3. Phase-Closure Status & Upcoming Stage D Checkpoints

- **Historical Git Author PII Scrub (`git-filter-repo`) — COMPLETED (`D04`):** Виконано на `main` (`637d863`) через `uvx git-filter-repo --mailmap`; локальний `sandbox/` збережено, `scripts/privacy_check.py` проходить.
- **Pending for End of Phase 1.2 (`M1.2` / Pre-Release Closure):** Запустити повний Stage D аудит (`.agents/skills/audit-code/SKILL.md`: Supply-Chain / `uv.lock` / CI SHA pinning / License compatibility + Clean-Start Reproducibility & Docs Parity для `README.md`, `docs/USER_GUIDE.md`, CLI `--help`, `--json` і exit codes).
