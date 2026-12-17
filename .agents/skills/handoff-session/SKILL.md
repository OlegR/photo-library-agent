---
name: handoff-session
description: >-
  Close the current work phase/conversation cleanly, export session time and token
  metrics into Google Sheet `Session Metrics`, update living `docs/HANDOFF.md`
  (with conversation registry), commit/push handoff docs, and launch a clean
  new conversation for the next task/phase via Antigravity `ConversationService`.
  Use whenever the user says "закінчуємо цей діалог", "закінчуємо фазу і переходимо до...",
  or asks to hand off context into a fresh conversation.
---

# Session Closure & Handoff Skill

Follow this protocol strictly when closing the current conversation/phase and transitioning into `<NEXT_TASK_OR_PHASE>`.

## Canonical Destinations
- **Metrics Google Sheet (`Photo Library Agent - Session Metrics`):**
  - Spreadsheet ID: `1bo_8JGebNFm5vpbEcFY7cPXtqnC9oi61sEODIzp8SUA`
  - Structure: Tab **`Summary`** (totals + one row per session) + **one dedicated tab per dialog** (e.g., `D02_Business_Requirements`, `D03_Architecture_TechSpec`).
  - **Rule:** NEVER write or commit time/token metrics logs inside the repository workspace (`docs/` or Git).
- **Living Handoff Artifact:** `docs/HANDOFF.md` (single overwritten living file; no archive folder of old handoffs—previous sessions are indexed in its **Conversation Registry** table).

## Execution Steps

1. **Git & HITL Pre-Flight Check:**
   - Run `git status` and verify `docs/requirements/hitl_queue.md`.
   - Ensure no unfinished code/spec edits remain uncommitted or unpushed, and no open HITL queue items are left hanging silently. Commit/push pending phase changes first following `docs/GIT_WORKFLOW.md`.

2. **Determine Session Metadata & Collect Metrics:**
   - Read `docs/HANDOFF.md` (or check `Summary` tab in `1bo_8JGebNFm5vpbEcFY7cPXtqnC9oi61sEODIzp8SUA`) to assign the next sequential `<SESSION_CODE>` (e.g., `D02`, `D03`, ...) and `<TAB_NAME>` (e.g., `D02_Business_Requirements`).
   - Run `.agents/skills/handoff-session/scripts/collect_metrics.py --include-subagent-logs --session-code <SESSION_CODE> --title "<CURRENT_TITLE>" --tab-name "<TAB_NAME>" --desc "<ONE_SENTENCE_DESC>" --out-batch "<ARTIFACT_DIR>/scratch/metrics_<SESSION_CODE>.json"`.
   - *Sandbox note:* Try sandboxed first. If `--include-subagent-logs` reports `subagent_tokens_blocked > 0` due to sandbox restriction on sibling `brain/<subagent_id>/` directories, re-run **only** `collect_metrics.py` with `BypassSandbox: true` (keeping identical `toolSummary`) so subagent tokens are captured too (or note clearly if user declines).

3. **Write Session Metrics to Google Sheet:**
   - Create the new dialog tab:
     `gsheets mutate add-sheet 1bo_8JGebNFm5vpbEcFY7cPXtqnC9oi61sEODIzp8SUA --title "<TAB_NAME>"`
   - Batch-write details + append summary row:
     `gsheets mutate batch 1bo_8JGebNFm5vpbEcFY7cPXtqnC9oi61sEODIzp8SUA -f "<ARTIFACT_DIR>/scratch/metrics_<SESSION_CODE>.json"`

4. **Update Living `docs/HANDOFF.md`, Push & Merge Phase PR (`gh` CLI):**
   - **Append 1 row** to the **Conversation Registry (`Лістинг діалогів проєкту`)** table in `docs/HANDOFF.md`:
     `Session Code | Phase / Dialog Title | Link (conversation://<id>) | One-Sentence Summary | Metrics Sheet Tab`
   - **Overwrite** the **Current Handoff Snapshot** section with:
     - Current Git state (target `main` state / phase PR summary)
     - Summary of completed deliverables & active decision range (`DEC-*`)
     - **Mandatory Read Set** (exact files the next conversation must read first)
     - **Next Objective:** clear scope for `<NEXT_TASK_OR_PHASE>`
   - Stage, commit (`docs(handoff): close <SESSION_CODE> and hand off to <NEXT_PHASE>`), and push `docs/HANDOFF.md` cleanly.
   - Ensure the phase Pull Request into `main` exists (`gh pr create` using `.github/pull_request_template.md` if missing), squash-merge it (`gh pr merge --squash --delete-branch`), update local `main` (`git checkout main && git pull`), and prune obsolete merged branches (`BypassSandbox: true` only for network/`gh`/`.git` writes after sandboxed attempt).

5. **Create the Next Conversation (`conversations` skill):**
   - Inspect `.gemini/antigravity/builtin/skills/conversations/SKILL.md` syntax and call `POST http://$ANTIGRAVITY_LS_ADDRESS/product.v1.ConversationService/CreateConversation` (try sandboxed first; retry with `BypassSandbox: true` and identical `toolSummary` if sandbox blocks localhost port):
     - Pass `"projectId": "$ANTIGRAVITY_PROJECT_ID"`
     - `"title": "<NEXT_TASK_OR_PHASE>"`
     - `"tags"`: e.g. `["handoff", "<phase-tag>"]`
     - `"model"`: `"pro"` (or user-specified tier)
     - `"prompt"`: concise starter prompt instructing the fresh agent to read `GEMINI.md` and `docs/HANDOFF.md` first, link back to `[Previous Phase](conversation://<CURRENT_CONVERSATION_ID>)`, and begin `<NEXT_TASK_OR_PHASE>`.

6. **Final Handoff Summary to User:**
   - Present the final session time & token summary table, link to `Session Metrics` Google Sheet, clickable link to `docs/HANDOFF.md`, Git status/PR link, and clickable `[<NEXT_TASK_OR_PHASE>](conversation://<NEW_CONVERSATION_ID>)` link so the user can step straight into the new conversation.
