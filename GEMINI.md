# Project Agent Instructions (`GEMINI.md`)

This repository uses **Agent-Driven SDLC** with **Living Specs as Code**.

## Canonical Artifact Layout
- `docs/HANDOFF.md` — Living handoff snapshot and Project Conversation Registry (single rewritten handoff file; no historical handoff archive).
- `docs/requirements/` — Business & domain specs:
  - `intent_baseline.md` — Versioned stakeholder intent snapshot (never alter silently).
  - `domain_rules.md` — Authoritative domain invariants, folder/file conventions, and rules.
  - `prd.md` — Product scope, functional/non-functional requirements, and delivery phases.
  - `use_cases.md` — Given/When/Then scenarios and acceptance criteria.
  - `decision_log.md` — Settled product decisions (`ACCEPTED`, `REJECTED`, `DEFERRED`, `DEFERRED_TO_TECH_SPEC`, `ACCEPTED_RISK`, `WONTFIX`, `PROPOSED`).
  - `audit_report.md` — Latest output from the isolated adversarial requirements auditor.
- `docs/changes/` — Change Requests (`CR-XXX.md`) using `CR_TEMPLATE.md` for delta specification updates.
- `docs/architecture/` — Technical specs, ADRs, and eval plans (when created).

## Mandatory Workflows & Rules

1. **Git Workflow (`gh` CLI + GitHub Flow):** Follow `docs/GIT_WORKFLOW.md` (`gh` handles PR creation, branch cleanup, and gated/handoff squash-merges into `main`; Conventional Commits; wait for `"merge"` during active milestones, auto-merge at `handoff-session`; never commit personal media or local DBs).
2. **Anti-Drift / Delta Rule:** Once requirements are baselined, evolve specifications through Change Requests (`docs/changes/CR-XXX.md`) and versioned amendments to `intent_baseline.md` + `decision_log.md` rather than rewriting from scratch.
3. **Isolated Adversarial Requirements Audit Gate:**
   - When the user says **«Вимоги готові, тестуємо їх»** (or asks to verify/audit requirements or a Change Request), the primary agent (Orchestrator) **MUST NOT** perform the audit itself.
   - Instead, load and execute `.agents/skills/audit-requirements/SKILL.md`: spawn an isolated `requirements-auditor` subagent with fresh context, pass **only** the artifact file paths, let it write `docs/requirements/audit_report.md`, and surface only the concise verdict + Human-in-the-Loop questions.
4. **Audit Stop & Convergence Rules (Anti-Analysis-Paralysis Guard):**
   - **HITL Table Protocol:**
     - After the **first** audit iteration of a new specification, architecture milestone, or Change Request (`CR`), automatically place all discovered L1 stakeholder questions into `docs/requirements/hitl_queue.md` and Google Sheet `HITL_Queue` (`1oUB0EcPP9mwxpXodx583GmgSTaIbfis2lkFDnNM_1Ss`) whenever there are **`>= 2` questions** (if only **1** trivial question exists, ask directly in chat or log in the sheet as convenient).
     - On subsequent allowed iterations (before any Stop Rule fires), add new HITL questions to the table **only** if a genuine new **L1 blocker** appeared (irreversible data loss risk, Google Photos sync/privacy boundary risk, or a real business/UX fork that depends on stakeholder preference and cannot be settled safely without asking).
   - **Iteration & HITL Cap:** Limit isolated adversarial requirements audits to **max 2–3 full cycles** for a new baseline and **max 1–2 cycles** for a Change Request (`CR`). Once the cap is reached (or when the user instructs to stop), stop generating new HITL questions to the stakeholder.
   - **L1 vs L2 Spec Scope Boundary:** During business-requirements audits (`docs/requirements/` before `docs/architecture/`), `CRITICAL`/`FAIL` blockers are reserved strictly for: (a) irreversible data loss/overwrites or missing crash safety invariants, (b) violation of sync/privacy boundaries (`<ARCHIVE_ROOT>` / Google Photos leakage or cloud exposure), or (c) direct contradiction between stakeholder-approved L1 business rules. Low-level implementation details (internal SQL/journal schema columns, internal crash-step micro-ordering, exact pixel crop/resize edge formulas, partial `--ids` edge permutations) MUST be deferred to `DEFERRED_TO_TECH_SPEC` rather than blocking requirements.
   - **Safe Conservative Default / `ACCEPTED_RISK` Escape Hatch:** If 2nd/3rd-order ambiguities remain once the round cap is hit (or HITL is halted), the Orchestrator resolves them conservatively (preferring zero data loss and sync protection) as documented defaults (`ACCEPTED` under Stop-Rule approval, `ACCEPTED_RISK`, or `DEFERRED_TO_TECH_SPEC`) in `decision_log.md` without launching another audit loop.
   - **Diminishing Returns Guard:** Halt spec expansion immediately if newly reported defects arise exclusively from cross-interactions of prior audit fixes rather than core stakeholder intent.
   - **Code & Eval Verification Pivot:** Once core safety invariants and primary User Flows (`UC-*`) are baselined, verify remaining subtle interactions empirically via `docs/architecture/` (`EVALS.md` & tests) during milestone implementation rather than paper iterations.
5. **Session Closure, Metrics & Handoff Protocol:**
   - When the user says **«Закінчуємо цей діалог/задачу/фазу і переходимо до <назва>»** (or asks to hand off into a new conversation), execute `.agents/skills/handoff-session/SKILL.md`:
     1. Run Git & HITL pre-flight check (`git status` clean, pending phase work committed/pushed).
     2. Collect session timeline & token metrics via `.agents/skills/handoff-session/scripts/collect_metrics.py` and write them **only** to Google Sheet `Photo Library Agent - Session Metrics` (`1bo_8JGebNFm5vpbEcFY7cPXtqnC9oi61sEODIzp8SUA`: `Summary` tab + one dedicated sheet tab per dialog)—**never commit time/token metrics logs into Git**.
     3. Update living `docs/HANDOFF.md` (append one row to **Conversation Registry** and overwrite **Current Handoff Snapshot** + Mandatory Read Set), commit/push `docs/HANDOFF.md`, ensure the phase PR into `main` exists (`gh pr create`), squash-merge it (`gh pr merge --squash --delete-branch`), update local `main`, and prune obsolete merged branches.
     4. Automatically create the next conversation for `<назва>` via Antigravity `ConversationService/CreateConversation` (using the `conversations` skill) with `projectId`, title, and starter prompt pointing to `GEMINI.md`, `docs/HANDOFF.md`, and `[Previous](conversation://<id>)`.
