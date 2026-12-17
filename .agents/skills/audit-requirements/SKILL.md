---
name: audit-requirements
description: >-
  Run an isolated adversarial requirements audit (and Change Request regression check)
  on docs/requirements/. Use whenever the user says "Вимоги готові, тестуємо їх",
  asks to test/audit specs, or submits a Change Request (CR) for compatibility review.
---

# Audit Requirements Skill (Orchestrator Protocol)

You are the **Orchestrator**. You MUST NOT perform the requirements audit yourself—you have confirmation bias toward specs you helped draft. Instead, delegate the audit to a **fresh, isolated subagent** with zero conversation history.

## Execution Steps

1. **Locate Inputs (Paths Only):**
   Verify which requirement and architecture artifacts exist in the workspace:
   - `docs/requirements/intent_baseline.md`
   - `docs/requirements/domain_rules.md`
   - `docs/requirements/prd.md`
   - `docs/requirements/use_cases.md`
   - `docs/requirements/decision_log.md` (if present)
   - Optional CR / architecture / code paths (if present): `docs/changes/CR-*.md`, `docs/architecture/`, `src/`

2. **Define an Isolated Auditor Subagent (`define_subagent`):**
   - `Name`: `requirements-auditor`
   - `EnableWriteTools`: `true` (strictly needed so the auditor writes `docs/requirements/audit_report.md` directly)
   - `EnableSubagentTools`: `false`
   - `EnableMCPTools`: `false`
   - `SystemPrompt`: Use the exact **Adversarial Requirements Auditor** specification in [references/auditor_prompt.md](./references/auditor_prompt.md).

3. **Invoke the Subagent (`invoke_subagent`):**
   - `TypeName`: `requirements-auditor`
   - `Role`: `Adversarial Requirements Auditor`
   - Pass **only** the file paths to inspect (plus the active `CR-*.md` path if auditing a Change Request) and instruct it to execute Stages 1–5 (and Stage 6 if a CR, `docs/architecture/`, or `src/` exists), write `docs/requirements/audit_report.md`, and return **only** a concise summary (max 15 lines) with the Gate status and blocking HITL questions.
   - **NEVER** pass chat history, justifications, or hints about why specs were written a certain way.

4. **Sync HITL Queue & Enforce Stop & Convergence Rules (`GEMINI.md §4`):**
   - Wait for the subagent to finish (do not poll).
   - Respect the **Iteration & HITL Cap** (`max 2–3` full cycles for baseline specs/architecture stages, `max 1–2` cycles for a `CR`):
     - **Iteration 1 (first pass of a new baseline, architecture phase, or `CR`):** Whenever **`>= 2` L1 blocking/preference questions** exist, present the Gate Verdict, metrics, link to `docs/requirements/audit_report.md`, and sync open HITL questions into both `docs/requirements/hitl_queue.md` and Google Sheet (`1oUB0EcPP9mwxpXodx583GmgSTaIbfis2lkFDnNM_1Ss`, tab `HITL_Queue`). *(If only `1` trivial question exists, plain chat or the sheet are both fine.)*
     - **Subsequent allowed iterations (`<= cap`, before Stop Rules trigger):** Surface new HITL table questions **only** if a genuine new **L1 blocker** or true stakeholder-preference fork emerged that cannot be resolved safely via conservative defaults. When answered, record decisions in `docs/requirements/decision_log.md`, apply delta updates, mark rows `RESOLVED`, and re-run only while within cap.
     - If the iteration cap is reached, the stakeholder halts HITL, or remaining issues trigger the **Diminishing Returns / L2 Scope Boundary**: stop requesting stakeholder HITL answers, settle/defer remaining 2nd/3rd-order gaps via conservative safe defaults (`ACCEPTED_RISK` or `DEFERRED_TO_TECH_SPEC` in `decision_log.md`), sign off specs as `BASELINED — READY FOR ARCHITECTURE`, and move forward to `docs/architecture/` (`TECH_SPEC` / `EVALS.md`) & implementation.
