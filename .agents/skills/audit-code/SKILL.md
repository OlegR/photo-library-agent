---
name: audit-code
description: Run an isolated 3-agent parallel code, test-completeness, spec-conformance, and security/safety audit on code changes or pull requests. Covers Walking Skeleton, Full M1.1 (Domain-Math & NFR-1), M1.2 (Prompt-Injection & 8 GB Coexistence), and Pre-Release stage add-ons.
---

# Isolated 3-Agent Code, Test-Completeness & Security Audit (`audit-code`)

Use this skill to perform an independent, adversarial quality gate on implementation branches/PRs (`src/`, `tests/`, `scripts/`, `.github/`) without grading your own work inside the implementation context.

## 1. Core Pattern: 3 Parallel Read-Only Subagents

Spawn **3 isolated read-only subagents** (`EnableWriteTools: false`, same `inherit` model unless the user asks otherwise) **in parallel** on fresh context, passing **only** repository paths / PR diff scope and authoritative spec paths:

1. **`spec-conformance-auditor`** (`references/conformance_prompt.md`)
   - Verifies implementation against `docs/architecture/TECH_SPEC.md`, `docs/architecture/DIAGRAMS.md`, `docs/architecture/adr/ADR-001..005`, `docs/requirements/domain_rules.md`, and `docs/requirements/decision_log.md`.
   - Enforces `SIMP-001..005` (zero future-milestone stubs, clean layering DAG, no speculative abstractions) and bidirectional `TECH_SPEC.md <-> DIAGRAMS.md` synchronization.
2. **`code-quality-reviewer`** (`references/code_test_prompt.md`)
   - Audits correctness, concurrency/deadlocks, subprocess/stream/transaction lifecycle, resource bounds, typing (`mypy --strict`), error handling, and DRY simplicity.
   - **Mandatory Test-Completeness & Fault-Injection Gate:** Explicitly inspects `tests/unit/` and `tests/integration/` against `docs/architecture/EVALS.md` to uncover critical runtime/recovery branches (`Stage 8`, `Crash-Reconcile`, `ExifTool` hang/fallback, `EXDEV`, `.xmp` rollback, `DEC-037`, `flock`, `PathSandbox`) that are uncovered or mocked away despite a "green pytest" run.
3. **`security-safety-auditor`** (`references/security_prompt.md`)
   - Audits command/argument injection (`exiftool`, subprocesses), symlink/TOCTOU/path-traversal attacks (`O_NOFOLLOW`, `lstat`, `resolve()`), XML/XXE/DoS caps, destructive-write protections for `<ARCHIVE_ROOT>`, SQLite/lockfile permissions, CI supply-chain pinning, and public-repo privacy/secret/PII hygiene (`scripts/privacy_check.py`, `.gitignore`).

## 2. Stage-Specific Audit Add-ons Roadmap

Activate the add-ons matching the current project milestone (and keep earlier checks active):

| Stage | Baseline Gate | Stage-Specific Add-on Angles (Do Not Drop Across Phases) |
| :--- | :--- | :--- |
| **A. Walking Skeleton / Core Infra** (`M1.1 Foundation`) | 3 core auditors + **Test-Completeness / Fault-Injection Check** | Verify `Crash-Reconcile` Steps 0–3, `Stage 8` atomicity (`DEC-030`/`DEC-037`), single persistent `ExifTool` `-stay_open` protocol + sentinel/deadlock safety, `4 KB` + `defusedxml` prefilter, `LibraryDB` `BEGIN IMMEDIATE`/WAL, `GuardrailsPolicy` non-overlap + `flock`, and zero M1.2 stubs (`SIMP-001..005`). |
| **B. Full M1.1 Deterministic Pipeline** (`Stages 1–7b, RAW/HEIC/TZ/Dedup`) | Stage A + Domain & Scale Add-ons | **1) Domain-Math & Differential Audit:** Ukrainian NFD/NFC month folders (`Січень`..`Грудень`), `timezonefinder` UTC→local TZ math, `clock_shift`/`tz_retag` (`DEC-052`), Tier 1/2 anomaly heuristics, `pixel_hash_v1` normalization, RAW+JPEG companion inheritance (`DEC-045`).<br>**2) NFR-1 Stress & Fault-Injection:** Synthetic 100k tree (`<= 1.5 GB RSS`, `<= 30s` incremental index SLA, bounded ExifTool chunking, zero $O(N^2)$ scans). |
| **C. M1.2 Intelligence, Video & ReAct Agent** (`agent/`, Ollama, FFmpeg) | Stage B + AI Safety Add-ons | **1) Untrusted-Metadata Prompt-Injection & Tool-Boundary Audit:** Untrusted EXIF/XMP/filename strings MUST be structurally fenced/escaped before reaching LLM prompts; `AgentExecutor` MUST expose zero delete/shell/arbitrary-write tools and strictly gate `prefs` via `PendingPreferenceChange` + explicit confirmation.<br>**2) 8 GB Apple Silicon Coexistence:** Verify Ollama `keep_alive: "0"` unload before indexing, FFmpeg frame/RAM bounds, and `<= 1.5 GB` Python + `<= 3.2 GB` VLM headroom.<br>**3) Eval Calibration Review:** Verify `EVALS.md §3` precision/recall/F1 metrics on `sandbox/eval_dataset/`. |
| **D. Pre-Release / Public Distribution Hardening** | Stage C + Supply-Chain Add-ons | **1) Supply-Chain, Lockfile & License Audit (`GEMINI.md §6`):** Verify `uv.lock` reproducibility, vulnerability scan (`pip-audit`/`osv-scanner`) on locked deps, `.venv/lib/*/site-packages/*.pth` audit, GitHub Actions full 40-char SHA pinning, Homebrew/Ollama provenance & loopback checks, transitive open-source license compatibility for public distribution, and git history PII/secret cleanliness (`scripts/privacy_check.py`, `gitleaks`).<br>**2) Clean-Start Reproducibility & Docs Audit:** Verify `README.md` freshness, clean-environment installation reproducibility from scratch (incl. `USER_GUIDE.md` official install safety warnings), and full alignment between public CLI `--help`, `--json` output, and exit codes (`0`, `2`, `3`, `4`, `5`) and public documentation. |

## 3. Orchestrator Workflow & Bounded Execution Rules

1. **Define / Reuse Read-Only Auditors:** Ensure `spec-conformance-auditor`, `code-quality-reviewer`, and `security-safety-auditor` are defined with `EnableWriteTools: false`. Load the appropriate stage add-on checklist from Section 2 into each prompt when applicable.
2. **Pass Scope Paths Only:** Invoke all 3 subagents in parallel in one batch. Pass explicit target paths/PR scope and authoritative spec paths—never pass your own conclusions or implementation excuses.
3. **Consolidate & Verify:** Deduplicate overlapping findings by root cause. Before modifying code, directly inspect every cited bug line in files/tests so no false-positive fix is applied.
4. **Fix & Re-Verify (Bounded Stop Rule):**
   - Resolve `CRITICAL`, `MAJOR`, and high-value `MINOR` findings; defer pure cosmetic/speculative micro-details (`L3_CODE_DETAIL`) when safe (`GEMINI.md §4`).
   - Run the full automated gate (`ruff format --check`, `ruff check`, `mypy --strict`, `pytest`, `python3 scripts/privacy_check.py`) plus CI checks.
   - Sync `docs/architecture/TECH_SPEC.md` and `docs/architecture/DIAGRAMS.md` cleanly if implementation hardening altered documented layout, CLI options, or error contracts.
   - **No Infinite Audit Loops:** Run **1 consolidation + fix pass + automated verification**. Trigger at most **`+1` targeted re-check** ONLY if a fix materially rewrote `Stage 8`, `Crash-Reconcile`, SQLite DDL, `ExifTool` wire protocol, or `M1.2` `AgentExecutor` boundaries.
