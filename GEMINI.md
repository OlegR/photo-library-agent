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
- `docs/architecture/` — Technical specs (`TECH_SPEC.md`), ADRs (`adr/`), visual architecture diagrams (`DIAGRAMS.md`), eval plans (`EVALS.md`), and latest architecture audit output (`audit_report.md`).

## Mandatory Workflows & Rules

1. **Git Workflow (`gh` CLI + GitHub Flow):** Follow `docs/GIT_WORKFLOW.md` (`gh` handles PR creation, branch cleanup, and gated/handoff squash-merges into `main`; Conventional Commits; wait for `"merge"` during active milestones, auto-merge at `handoff-session`; never commit personal media or local DBs).
2. **Anti-Drift & Bidirectional Diagram Sync Rule:**
   - Once requirements are baselined, evolve specifications through Change Requests (`docs/changes/CR-XXX.md`) and versioned amendments to `intent_baseline.md` + `decision_log.md` rather than rewriting from scratch.
   - Keep `docs/architecture/DIAGRAMS.md` strictly synchronized in **both directions** with `TECH_SPEC.md`, `adr/*.md`, and `EVALS.md`: every module, boundary, state transition, DB table, or external integration changed in specs/ADRs/code MUST update `DIAGRAMS.md`, and any refinement made in `DIAGRAMS.md` MUST be reflected in `TECH_SPEC.md`/`adr/`.
3. **Isolated Adversarial Audit Gates (Requirements & Architecture):**
   - **Requirements Audit Gate:** When the user says **«Вимоги готові, тестуємо їх»** (or asks to verify/audit `docs/requirements/` or a Change Request), the primary agent (Orchestrator) **MUST NOT** perform the audit itself. Instead, load and execute `.agents/skills/audit-requirements/SKILL.md`: spawn an isolated `requirements-auditor` subagent with fresh context, pass **only** the artifact file paths, let it write `docs/requirements/audit_report.md`, and surface only the concise verdict + Human-in-the-Loop questions.
   - **Architecture Audit Gate (2-Stage Bounded Flow):** When the user says **«Архітектура готова, тестуємо її»** (or asks to verify/audit `docs/architecture/` before Milestone coding or after an architecture update), the Orchestrator **MUST NOT** perform the audit itself. Instead, load and execute `.agents/skills/audit-architecture/SKILL.md` (running all subagents on the same `inherit` model — no cross-model review unless explicitly requested):
     1. **Stage 1 (`architecture-auditor`, `max 1–2` cycles):** Spawn an isolated `architecture-auditor` with fresh context passing **only** file paths, let it write Part A of `docs/architecture/audit_report.md`, resolve pure L2 technical defects directly in `docs/architecture/` (`DIAGRAMS.md` kept in sync), and escalate only genuine L1/preference HITL forks.
     2. **Stage 2 (`simplicity-reviewer`, strictly `1` pass after `0 CRITICAL`):** Once Stage 1 converges (`0 CRITICAL`), automatically spawn a fresh isolated read-only `simplicity-reviewer` (`EnableWriteTools: false`) to check for YAGNI / over-engineering / premature M1.2 abstractions in M1.1 without weakening `DEC-*` safety or `Crash-Reconcile` invariants.
     3. **Unified Report & No Infinite Loops:** Consolidate both checks into the single final `docs/architecture/audit_report.md` (Part A: Safety & Consistency + Part B: Simplicity & YAGNI). Do **not** auto-retrigger `architecture-auditor` for safe L2/L3 simplifications; only allow at most **`+1` final targeted safety check** if a stakeholder-approved simplification alters SQLite DDL or the `Stage 8 / Crash-Reconcile` state machine.
4. **Audit Stop & Convergence Rules (Anti-Analysis-Paralysis Guard):**
   - **HITL Table Protocol:**
     - After the **first** audit iteration of a new specification, architecture milestone, or Change Request (`CR`), automatically place all discovered L1 stakeholder questions into `docs/requirements/hitl_queue.md` and Google Sheet `HITL_Queue` (`1oUB0EcPP9mwxpXodx583GmgSTaIbfis2lkFDnNM_1Ss`) whenever there are **`>= 2` questions** (if only **1** trivial question exists, ask directly in chat or log in the sheet as convenient).
     - On subsequent allowed iterations (before any Stop Rule fires), add new HITL questions to the table **only** if a genuine new **L1 blocker** appeared (irreversible data loss risk, Google Photos sync/privacy boundary risk, or a real business/UX fork that depends on stakeholder preference and cannot be settled safely without asking).
   - **Iteration & HITL Cap:** Limit isolated adversarial requirements audits to **max 2–3 full cycles** for a new baseline, **max 1–2 cycles** for a Change Request (`CR`), and **max 1–2 cycles** for `architecture-auditor` + **strictly `1` pass** for `simplicity-reviewer` on Architecture (`docs/architecture/`). Once the cap is reached (or when the user instructs to stop), stop generating new HITL questions to the stakeholder.
   - **L1 vs L2 vs L3 Scope Boundary:**
     - During business-requirements audits (`docs/requirements/` before `docs/architecture/`), `CRITICAL`/`FAIL` blockers are reserved strictly for: (a) irreversible data loss/overwrites or missing crash safety invariants, (b) violation of sync/privacy boundaries (`<ARCHIVE_ROOT>` / Google Photos leakage or cloud exposure), or (c) direct contradiction between stakeholder-approved L1 business rules. Low-level technical design details MUST be deferred to `DEFERRED_TO_TECH_SPEC` rather than blocking requirements.
     - During architecture audits (`docs/architecture/` before `src/`), `CRITICAL`/`FAIL` blockers are reserved strictly for: (a) L1 safety/sync/privacy drift, (b) broken crash-recovery/transaction atomicity or data-loss race windows, (c) fundamental `8 GB RAM` / `NFR-1` infeasibility, or (d) public-repo security/privacy gaps. Pure code-level micro-details (`L3_CODE_DETAIL`) MUST be deferred to Milestone implementation & tests rather than blocking architecture.
   - **Safe Conservative Default / `ACCEPTED_RISK` Escape Hatch:** If 2nd/3rd-order ambiguities remain once the round cap is hit (or HITL is halted), the Orchestrator resolves them conservatively (preferring zero data loss and sync protection) as documented defaults (`ACCEPTED` under Stop-Rule approval, `ACCEPTED_RISK`, or `DEFERRED_TO_TECH_SPEC`) in `decision_log.md` without launching another audit loop.
   - **Diminishing Returns Guard:** Halt spec expansion immediately if newly reported defects arise exclusively from cross-interactions of prior audit fixes rather than core stakeholder intent.
   - **Code & Eval Verification Pivot:** Once core safety invariants and primary User Flows (`UC-*`) are baselined, verify remaining subtle interactions empirically via `docs/architecture/` (`EVALS.md` & tests) during milestone implementation rather than paper iterations.
5. **Session Closure, Metrics & Handoff Protocol:**
   - When the user says **«Закінчуємо цей діалог/задачу/фазу і переходимо до <назва>»** (or asks to hand off into a new conversation), execute `.agents/skills/handoff-session/SKILL.md`:
     1. Run Git & HITL pre-flight check (`git status` clean, pending phase work committed/pushed).
     2. Collect session timeline & token metrics via `.agents/skills/handoff-session/scripts/collect_metrics.py` and write them **only** to Google Sheet `Photo Library Agent - Session Metrics` (`1bo_8JGebNFm5vpbEcFY7cPXtqnC9oi61sEODIzp8SUA`: `Summary` tab + one dedicated sheet tab per dialog)—**never commit time/token metrics logs into Git**.
     3. Update living `docs/HANDOFF.md` (append one row to **Conversation Registry** and overwrite **Current Handoff Snapshot** + Mandatory Read Set), commit/push `docs/HANDOFF.md`, ensure the phase PR into `main` exists (`gh pr create`), squash-merge it (`gh pr merge --squash --delete-branch`), update local `main`, and prune obsolete merged branches.
     4. Automatically create the next conversation for `<назва>` via Antigravity `ConversationService/CreateConversation` (using the `conversations` skill) with `projectId`, title, and starter prompt pointing to `GEMINI.md`, `docs/HANDOFF.md`, and `[Previous](conversation://<id>)`.
