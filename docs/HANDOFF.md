# Project Session Handoff & Conversation Directory

Living handoff entrypoint for transitioning between project phases without carrying noisy conversation history. Always read [GEMINI.md](../GEMINI.md) alongside this file at the start of a new conversation.

---

## 1. Conversation Registry (Лістинг діалогів проєкту)

| # | Назва діалогу / Фаза | Посилання | Короткий опис (1 речення) | Вкладка метрик |
| :--- | :--- | :--- | :--- | :--- |
| `D01` | Building First Photo Agent | [Building First Photo Agent](conversation://d3e7af46-2774-448f-8601-ad7d93b37de3) | Первинне обговорення ідеї, цілей та проєктування фото-агента. | `(pre-tracking)` |
| `D02` | Phase 1: Git Workflow & Business Requirements | [Phase 1: Business Requirements](conversation://337c54d5-a5e1-4758-a28a-fd29ef01f517) | Налаштовано GitHub Flow + `gh` CLI, Living Specs, аудит/стоп-правила, `Session Metrics` та завершено базлайнінг бізнес-вимог Phase 1 (`DEC-001`..`DEC-053`). | `D02_Business_Requirements` |
| `D03` | Phase 2: Architecture & Technical Design | [Phase 2: Architecture & Technical Design](conversation://8f9376e2-1a00-48a9-a4f3-9d29cb5fe7a1) | Спроєктовано архітектуру Phase 2 (`TECH_SPEC`, `ADR-001..005`, `DIAGRAMS`, `EVALS`), пройдено 2-етапний аудит і `Simplicity/YAGNI` та налаштовано `Privacy/Secret Guard`. | `D03_Architecture_TechSpec` |

*Повна статистика часу та токенів по діалогах зберігається поза Git у Google-таблиці `Photo Library Agent - Session Metrics` (`1bo_8JGebNFm5vpbEcFY7cPXtqnC9oi61sEODIzp8SUA`).*

---

## 2. Current Handoff Snapshot

- **Status:** `Phase 2 Architecture BASELINED & MERGED to main (Ready for Milestone 1.1: Deterministic Core)`
- **Git State:** Уся архітектурна специфікація Phase 2, діаграми з правилами двостороннього синку, 2-етапний гейт `audit-architecture` + `simplicity-reviewer`, `.gitignore` та автоматичний `Privacy & Secret Guard` інтегровані у `main` через Squash PR з гілки `docs/architecture`.
- **Completed Deliverables:**
  - Технічна архітектура Phase 2: [TECH_SPEC.md](architecture/TECH_SPEC.md), [DIAGRAMS.md](architecture/DIAGRAMS.md) (8 діаграм із контурами й стейт-машиною), `ADR-001..005`, [EVALS.md](architecture/EVALS.md) та [audit_report.md](architecture/audit_report.md) (`BASELINED / READY FOR MILESTONE 1.1` після 2 раундів `architecture-auditor` + 1 проходу `simplicity-reviewer`).
  - Двосторонній синк діаграм і двоступеневий аудит (`Audit <= 2 → 1× Simplicity → Unified Report`, без крос-модельного рев’ю) закріплено в [GEMINI.md](../GEMINI.md), `.agents/skills/audit-architecture/` та `.github/pull_request_template.md`.
  - Безпека публічного репозиторію: розширено `.gitignore`, створено [privacy_check.py](../scripts/privacy_check.py), локальні `.githooks/pre-commit` + `.githooks/pre-push` (`core.hooksPath=.githooks`), CI-воркфлоу [privacy-guard.yml](../.github/workflows/privacy-guard.yml), налаштовано `noreply` Git email і GitHub Code Security / Push Protection.
  - Зафіксовано апаратні параметри локального середовища (`Apple M1`, `8 GB RAM`, `macOS 27.0.1`, `exiftool 13.59`, `python@3.12` + `3.14.4`; `uv` і `ffmpeg` встановлюються у M1.1 / M1.2 відповідно) та погоджено ізольований `sandbox/` + синтетичний 100k `NFR-1` бенчмарк.
- **Mandatory Read Set (прочитати першими в новому діалозі):**
  1. [GEMINI.md](../GEMINI.md)
  2. [TECH_SPEC.md](architecture/TECH_SPEC.md)
  3. [DIAGRAMS.md](architecture/DIAGRAMS.md)
  4. [EVALS.md](architecture/EVALS.md)
  5. `docs/architecture/adr/` (`ADR-001`..`ADR-005`)
  6. `docs/requirements/` (`intent_baseline.md`, `decision_log.md`, `domain_rules.md`, `prd.md`, `use_cases.md` — як авторитетний L1-бейзлайн)
- **Next Objective (`Milestone 1.1 — Deterministic Ingestion Core`):**
  1. Ініціалізувати Python-середовище (`brew install uv`, перевірити сумісність `arm64` wheels під Python `3.14` із fallback на `3.12` через `uv python pin 3.12`, `uv sync`), налаштувати `pyproject.toml` (`ruff`, `mypy --strict`, `pytest`) та `.github/workflows/ci.yml` (`ubuntu-latest` + `macos-latest`, без `ffmpeg` на етапі M1.1).
  2. Побудувати **Walking Skeleton** + **Architecture Fitness Functions** (`test_architecture_imports.py`, `LibraryDB` `schema_version = 1`, `GuardrailsPolicy`, `ExifToolBatchAdapter` 1 `-stay_open` процес, `MagicBytes` 4 KB префільтр, `AtomicFS` + `Crash-Reconcile`) на новій гілці `feat/m11-core` від чистого `main`.
  3. Реалізувати та протестувати повний детермінований M1.1 пайплайн (`index_archive`, `plan_inbox_ingest`, `needs-date list/resolve`, `apply`/`execute_plan`, `Stage 8` + `Crash-Reconcile` fault-injection тести, і синтетичний 100k `NFR-1` бенчмарк) строго без заглушок M1.2 згідно з `SIMP-001`.

---

## 3. Deferred Phase-Closure Reminders

- **[DEFERRED → End of Phase 1.1 (`M1.1` Closure)]: Historical Git Author PII Scrub (`git-filter-repo`):**
  - Historical `main` commits `3f3b475`, `d9d2403`, and `2290beb` contain personal email / local `.local` hostname metadata in Git author/committer headers (and local git config should use GitHub noreply email before later pushes).
  - **Action when closing Phase 1.1:** Explicitly confirm with the stakeholder and decide whether to rewrite those historical commits via `git-filter-repo` (`.mailmap`) + `git push --force-with-lease` before final public release, and run the Stage D Supply-Chain / Git-History hygiene check. **Never rewrite `main` history without an explicit command.**
