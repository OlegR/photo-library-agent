---
name: audit-architecture
description: >-
  Run an isolated adversarial architecture & technical design audit on
  docs/architecture/ (TECH_SPEC.md, adr/*.md, EVALS.md) against baselined
  docs/requirements/. Use whenever the user says "Архітектура готова, тестуємо її",
  or asks to verify/audit technical architecture specs before Milestone coding.
---

# Audit Architecture Skill (Orchestrator Protocol)

You are the **Orchestrator**. You MUST NOT perform the architecture audit yourself—you have confirmation bias toward technical specs you authored. Instead, delegate the audit to a **fresh, isolated subagent** with zero conversation history.

## Execution Steps

1. **Locate Inputs (Paths Only):**
   Verify all upstream requirements and architecture artifacts in the workspace:
   - Upstream L1 Baselined Specs (Authoritative Truth):
     - `docs/requirements/intent_baseline.md`
     - `docs/requirements/domain_rules.md`
     - `docs/requirements/prd.md`
     - `docs/requirements/use_cases.md`
     - `docs/requirements/decision_log.md`
   - Architecture Artifacts Under Audit:
     - `docs/architecture/TECH_SPEC.md`
     - `docs/architecture/DIAGRAMS.md`
     - All `docs/architecture/adr/ADR-*.md` files (enumerate exact file paths)
     - `docs/architecture/EVALS.md`
   - Hygiene / Repo Context (if present):
     - `.gitignore`, `.github/pull_request_template.md`
     - Optional `docs/changes/CR-*.md`, `.github/workflows/*.yml`, `src/` (if present)

2. **Define an Isolated Auditor Subagent (`define_subagent`):**
   - `Name`: `architecture-auditor`
   - `EnableWriteTools`: `true` (strictly needed so the auditor writes `docs/architecture/audit_report.md` directly)
   - `EnableSubagentTools`: `false`
   - `EnableMCPTools`: `false`
   - `SystemPrompt`: Use the exact **Adversarial Architecture Auditor** specification in [references/auditor_prompt.md](./references/auditor_prompt.md).

3. **Invoke the Subagent (`invoke_subagent`):**
   - `TypeName`: `architecture-auditor`
   - `Role`: `Adversarial Architecture Auditor`
   - Pass **only** the file paths to inspect and instruct it to execute Stages 1–6, write `docs/architecture/audit_report.md`, and return **only** a concise summary (max 15 lines) with the Gate status (`PASS` / `CONDITIONAL PASS` / `FAIL`), severity counts, and any blocking HITL questions.
   - **NEVER** pass chat history, design justifications, or hints about why technical decisions were made.

4. **Resolve L2 Findings, Sync HITL Queue & Enforce Stop Rules (`GEMINI.md §4`):**
   - Wait for the subagent to finish (do not poll).
   - Respect the **Architecture Iteration Cap (`max 1–2` cycles)**:
     - **Pure L2 Technical Fixes (no L1 drift, no UX/hardware fork):** Fix directly in `docs/architecture/TECH_SPEC.md`, `DIAGRAMS.md`, `adr/`, and `EVALS.md` without bothering the stakeholder with HITL questions.
     - **True L1 Drift or Major Preference Fork (cannot be resolved safely by conservative technical defaults):** Whenever `>= 2` genuine stakeholder questions exist on Iteration 1, sync them into both `docs/requirements/hitl_queue.md` and Google Sheet `HITL_Queue` (`1oUB0EcPP9mwxpXodx583GmgSTaIbfis2lkFDnNM_1Ss`, tab `HITL_Queue`) and surface the Gate verdict + link to `docs/architecture/audit_report.md` (if only `1` question exists, ask directly in chat or log in the sheet).
     - **Stop & Convergence Guard (`max 2 cycles` or Diminishing Returns / L2 vs L3 Code Boundary):** Never spin past 2 audit cycles. Pure code-level micro-details (`L3_CODE_DETAIL`) belong in Milestone implementation (`src/`) and `pytest` / `EVALS.md` verification rather than endless paper edits.

5. **Run Single-Shot Simplicity / YAGNI Review (`simplicity-reviewer`, strictly `1` pass after `0 CRITICAL`):**
   - Define `simplicity-reviewer` (`EnableWriteTools: false`, `EnableSubagentTools: false`, `EnableMCPTools: false`) using [references/simplicity_prompt.md](./references/simplicity_prompt.md).
   - Invoke with `Model: inherit` (same model, no cross-model review unless explicitly asked), passing **only** file paths (`docs/architecture/*` + `docs/requirements/*`), and wait for completion.

6. **Consolidate Unified Final Report (`Part A + Part B`) & Apply Safe Simplifications (No Ping-Pong Loop):**
   - Evaluate every `SIMP-*` item strictly against `DEC-*`, `Crash-Reconcile`, and `Guardrails`:
     - **`SAFE_TO_SIMPLIFY` / `DEFER_IMPLEMENTATION`** that preserve all DDL/`Crash-Reconcile`/`Guardrails` invariants → apply cleanly (keeping `DIAGRAMS.md` in sync) or surface clearly with the report; do **NOT** re-trigger `architecture-auditor`.
     - Any proposal that touches SQLite DDL or the `Stage 8 / Crash-Reconcile` state machine → keep `KEEP_ESSENTIAL` by default, or if the stakeholder explicitly approves modifying DDL/state transitions, run at most **`+1` final targeted safety check** (`architecture-auditor`).
   - Append **Part B: Simplicity & YAGNI Review (`simplicity-reviewer`)** + unified Gate outcome (`BASELINED — READY FOR MILESTONE 1.1`) into `docs/architecture/audit_report.md` so both checks live in one authoritative report.
