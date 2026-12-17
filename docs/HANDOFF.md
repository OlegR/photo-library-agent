# Project Session Handoff & Conversation Directory

Living handoff entrypoint for transitioning between project phases without carrying noisy conversation history. Always read [GEMINI.md](../GEMINI.md) alongside this file at the start of a new conversation.

---

## 1. Conversation Registry (Лістинг діалогів проєкту)

| # | Назва діалогу / Фаза | Посилання | Короткий опис (1 речення) | Вкладка метрик |
| :--- | :--- | :--- | :--- | :--- |
| `D01` | Building First Photo Agent | [Building First Photo Agent](conversation://d3e7af46-2774-448f-8601-ad7d93b37de3) | Первинне обговорення ідеї, цілей та проєктування фото-агента. | `(pre-tracking)` |
| `D02` | Phase 1: Git Workflow & Business Requirements | [Phase 1: Business Requirements](conversation://337c54d5-a5e1-4758-a28a-fd29ef01f517) | Налаштовано GitHub Flow, Living Specs та завершено базлайнінг бізнес-вимог Phase 1 (`DEC-001`..`DEC-053`). | `D02_Business_Requirements` *(оновлюється при закритті)* |

*Повна статистика часу та токенів по діалогах зберігається поза Git у Google-таблиці `Photo Library Agent - Session Metrics` (`1bo_8JGebNFm5vpbEcFY7cPXtqnC9oi61sEODIzp8SUA`).*

---

## 2. Current Handoff Snapshot

- **Status:** `Phase 1 Business Requirements BASELINED (Ready for Architecture)`
- **Branch / Commit State:** `docs/business-requirements` (PR до `main`: https://github.com/OlegR/photo-library-agent/pull/new/docs/business-requirements; змерджити перед стартом `docs/architecture/` або відгалузитися від оновленого `main`).
- **Completed Deliverables:**
  - Авторизовані бізнес-правила та специфікації (`intent_baseline.md v1.10`, `prd.md v1.0`, `domain_rules.md`, `use_cases.md`, `decision_log.md DEC-001..DEC-053`).
  - Правила аудиту, стоп-правила та протокол HITL-таблиці (`GEMINI.md §3–4`, `.agents/skills/audit-requirements/`).
  - Механізм закриття діалогів, обліку метрик у Google Sheets та авто-створення наступного діалогу (`GEMINI.md §5`, `.agents/skills/handoff-session/`).
- **Mandatory Read Set (прочитати першими в новому діалозі):**
  1. [GEMINI.md](../GEMINI.md)
  2. [intent_baseline.md](requirements/intent_baseline.md)
  3. [decision_log.md](requirements/decision_log.md)
  4. [domain_rules.md](requirements/domain_rules.md)
  5. [prd.md](requirements/prd.md)
  6. [use_cases.md](requirements/use_cases.md)
- **Next Objective (`Phase 2 — Architecture & Technical Design`):**
  1. Створити гілку `docs/architecture` від актуального `main`.
  2. Спроєктувати та зафіксувати `docs/architecture/TECH_SPEC.md`, архітектурні рішення `docs/architecture/adr/` (SQLite/index schema, `staging_journal` DDL, критерії модульності `UI → Agent/Executor → Guardrails → Tools → Local LLM/VLM`, `DEFERRED_TO_TECH_SPEC` деталі) та план оцінки якості `docs/architecture/EVALS.md`.
  3. Підготувати специфікацію до реалізації **Milestone 1.1** (`CLI + Headless Core API + Guardrails + exiftool staging pipeline`).
