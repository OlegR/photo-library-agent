# Project Session Handoff & Conversation Directory

Living handoff entrypoint for transitioning between project phases without carrying noisy conversation history. Always read [GEMINI.md](../GEMINI.md) alongside this file at the start of a new conversation.

---

## 1. Conversation Registry (Лістинг діалогів проєкту)

| # | Назва діалогу / Фаза | Посилання | Короткий опис (1 речення) | Вкладка метрик |
| :--- | :--- | :--- | :--- | :--- |
| `D01` | Building First Photo Agent | [Building First Photo Agent](conversation://d3e7af46-2774-448f-8601-ad7d93b37de3) | Первинне обговорення ідеї, цілей та проєктування фото-агента. | `(pre-tracking)` |
| `D02` | Phase 1: Git Workflow & Business Requirements | [Phase 1: Business Requirements](conversation://337c54d5-a5e1-4758-a28a-fd29ef01f517) | Налаштовано GitHub Flow + `gh` CLI, Living Specs, аудит/стоп-правила, `Session Metrics` та завершено базлайнінг бізнес-вимог Phase 1 (`DEC-001`..`DEC-053`). | `D02_Business_Requirements` |

*Повна статистика часу та токенів по діалогах зберігається поза Git у Google-таблиці `Photo Library Agent - Session Metrics` (`1bo_8JGebNFm5vpbEcFY7cPXtqnC9oi61sEODIzp8SUA`).*

---

## 2. Current Handoff Snapshot

- **Status:** `Phase 1 Business Requirements BASELINED & MERGED to main (Ready for Phase 2: Architecture)`
- **Git State:** Вся специфікація Phase 1 (`DEC-001`..`DEC-053`), правила аудиту/стоп-правил та `handoff-session` інтегровані у `main` через Squash PR з гілки `docs/business-requirements`.
- **Completed Deliverables:**
  - Авторизовані бізнес-правила та специфікації (`intent_baseline.md v1.10`, `prd.md v1.0`, `domain_rules.md`, `use_cases.md`, `decision_log.md DEC-001..DEC-053`).
  - Правила аудиту, стоп-правила (`max 2–3 / 1–2` ітерації, L1 vs L2) та протокол HITL-таблиці (`GEMINI.md §3–4`, `.agents/skills/audit-requirements/`).
  - Налаштовано `gh` CLI PR-цикл (`GIT_WORKFLOW.md`), Google-таблиці `HITL_Queue` та `Session Metrics`, а також механізм `handoff-session` (`GEMINI.md §5`, `.agents/skills/handoff-session/`).
- **Mandatory Read Set (прочитати першими в новому діалозі):**
  1. [GEMINI.md](../GEMINI.md)
  2. [intent_baseline.md](requirements/intent_baseline.md)
  3. [decision_log.md](requirements/decision_log.md)
  4. [domain_rules.md](requirements/domain_rules.md)
  5. [prd.md](requirements/prd.md)
  6. [use_cases.md](requirements/use_cases.md)
- **Next Objective (`Phase 2 — Архітектура та технічне проєктування`):**
  1. Створити гілку `docs/architecture` від актуального `main`.
  2. Перевірити локальне середовище macOS (чип Apple Silicon, RAM, `uv`, `python`, `exiftool`, `ffmpeg`), доповнити `.gitignore` рештою дозволених медіа-розширень (`.cr2`, `.nef`, `.arw`, `.dng`, `.tiff`, `.tif`, `.avi`, `.m4v`, `.3gp`, `.mpg`, `.mpeg`, `.xmp`, `.aae`) та визначити ізольований локальний тестовий стенд.
  3. Спроєктувати та зафіксувати `docs/architecture/TECH_SPEC.md`, архітектурні рішення `docs/architecture/adr/` (SQLite/Library Index + `staging_journal` DDL, шари `UI → Agent/Executor → Guardrails → Tools → Local LLM/VLM`, закриття `DEFERRED_TO_TECH_SPEC` пунктів) і `docs/architecture/EVALS.md` + CI/Code DoD.
  4. Затвердити архітектуру (із дотриманням `GEMINI.md §4` Stop Rules та HITL-таблиці) перед стартом реалізації **Milestone 1.1**.
