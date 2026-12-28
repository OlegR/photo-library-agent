# ADR-005: Local VLM/LLM Provider Abstraction & 8 GB Apple Silicon Memory Budget (M1.2)

- **Status:** `ACCEPTED`
- **Date:** `2026-12-17`
- **Deciders:** Stakeholder + Architecture Phase
- **Related Specs:** [intent_baseline.md §2](../../requirements/intent_baseline.md#2-core-user-constraints--architectural-expectations-v10), [prd.md §5 NFR-1, NFR-2](../../requirements/prd.md), `DEC-001`, `DEC-002`, `DEC-017`, `DEC-036`, `DEC-050`

---

## 1. Context

Target hardware verified in Phase 2 Step 1 is **Apple M1 (`arm64`) with 8 GB Unified Memory (RAM)**, with `ollama` CLI (`0.40.16`) already present on the machine.

Constraints:
1. **100% Local Privacy (`DEC-001`):** Personal family photos and metadata must NEVER leave the machine to external cloud LLM/VLM APIs.
2. **Coexistence in 8 GB Unified Memory:**
   - macOS itself consumes ~2.0–2.8 GB baseline RAM.
   - Python process budget is capped at `<= 1.5 GB` RSS (`NFR-1`).
   - That leaves **~3.5–4.5 GB max headroom** for a local VLM + KV cache before macOS begins heavy SSD swap thrashing.
   - Running a 7B/8B/11B VLM (~5–7 GB quantized) concurrently with Python indexing would OOM or freeze the Mac.
3. **Scope of AI Usage (M1.2 only):**
   - **M1.1** uses **zero** LLM/VLM (`100%` deterministic).
   - **M1.2** uses VLM/LLM strictly for:
     1. Stage 3 Clutter classification (screenshots, receipts, documents, memes vs real photos)
     2. Stage 6c Burst best-shot selection (tie-breaking / smiling / open eyes / framing across `>= 2` frames)
     3. Stage 7 `bad_framing` (and corroborating severe `blur` when ambiguous)
     4. Stage 7b `day_approx` / `approx` daytime-to-evening bucket classification (`morning`, `midday`, `sunset`, `evening`, `night`, plus video keyframes)
     5. Natural-language `Agent/Executor` orchestration (`set_preference`, `reset_preference`, `ingest`, `needs-date`)

---

## 2. Decision

1. **Provider-Agnostic `LocalModelProvider` Protocol (`src/photo_library_agent/tools/vlm_provider.py`, M1.2 Only):**
   - Define one unified `LocalModelProvider` protocol exposing vision classification methods (`classify_clutter`, `pick_burst_keeper`, `assess_framing`, `classify_day_bucket`), chat tool-calling (`chat_with_tools`), and `unload_model()`, with structured JSON outputs validated by Pydantic.
   - **Default Primary Runtime:** **Local `Ollama` HTTP adapter (`http://127.0.0.1:11434`, unconditional strict loopback validation — Guardrails fail fast with `PolicyError` on any non-loopback host/IP!)** — matches the user's pre-installed `ollama` runtime and automatically handles model lifecycle.
   - **Optional Future Backend:** `mlx-vlm` in-process/subprocess adapter can implement the exact same `LocalModelProvider` protocol if M1.2 evals show superior latency/memory on M1.
2. **8 GB RAM Model Sizing & Sequential Memory Lifecycle:**
   - **Single Shared Multimodal Model:** Use **one shared 2B–4B 4-bit quantized multimodal VLM** (footprint ~1.9–3.4 GB VRAM/RAM; local eval candidates `qwen3-vl:2b`, `qwen2.5vl:3b`, `gemma3:4b` — exact winner selected empirically via `EVALS.md`) for both chat tool-calling and vision stages so `Ollama` never keeps two separate 3 GB models resident simultaneously on 8 GB Unified Memory (if ever configured with distinct model names, `AgentExecutor` MUST issue `keep_alive: "0"` unload before invoking vision stages). Pass `think=False` during single-turn vision JSON classification on thinking-enabled models (`qwen3-vl:2b`) to eliminate wasted reasoning tokens/KV cache, and support a structured-JSON ReAct action fallback in `OllamaModelAdapter.chat_with_tools` / `AgentExecutor` when the selected shared VLM (`qwen2.5vl:3b`, `gemma3:4b`) lacks native Ollama `tools` capability.
   - **Resize Before VLM Inference:** Pre-downscale candidate image/keyframe in Pillow to max longest edge `<= 768px` (or `<= 1024px` where detail matters for receipts/faces) before encoding JPEG base64 to minimize VLM vision token count, KV-cache RAM, and per-image latency.
   - **Sequential Execution & Explicit Unload (`keep_alive`):**
     - **Never** run `index_archive` or `Stage 1–2` 100k SHA/pixel/pHash indexing concurrently with loaded model weights (`0 MB` Ollama memory footprint during `index_archive` and `Stages 1–2`).
     - Before `index_archive` or `Stage 1–2`, `AgentExecutor` / `PhotoLibraryCore` MUST always call `unload_model()` (`keep_alive: "0"`) whenever a model may have been loaded during a chat session.
     - Before `Stage 3 / 6c / 7`, Python releases large temporary decoding buffers (`gc.collect()`), sends inference batches sequentially (concurrency `= 1`), and calls `unload_model()` (`keep_alive: "0"`) once planning completes so peak system memory stays safely inside 8 GB Unified Memory.
3. **Graceful Degradation on VLM Timeout / Malformed Output:**
   - Hard per-call timeout + strict Pydantic JSON parsing (`temperature = 0`).
   - If VLM fails/times out on **Stage 6c (Bursts)** → fall back deterministically to `sharpness → exposure_balance → EXIF score → byte size → filename` (`domain_rules.md §5.2.4`).
   - If VLM fails on **Stage 7b (`approx` buckets)** → fall back to `midday` (`videos`) / M1.1 deterministic sort chain (`domain_rules.md §4.4`).
   - If VLM fails on **Stage 3 / 7 (`screenshots` / `low_quality`)** → treat conservatively (never silently quarantine on model error; log warning in `DryRunPlan.warnings[]` and preserve photo for archive or retry).

---

## 3. Options Considered

| Option | Pros | Cons | Verdict |
| :--- | :--- | :--- | :--- |
| **A. Loopback `Ollama` (`127.0.0.1`) + 2B–4B Q4 VLM + `LocalModelProvider` abstraction** | Already installed on user's Mac; process isolation (Ollama automatically unloads weights via `keep_alive`); easy model A/B comparison in `EVALS.md`; zero Python C-build pain. | Requires local Ollama daemon running in M1.2; slightly slower than native MLX on some workloads. | **Selected (Default)** |
| **B. Direct `mlx-vlm` in Python process** | Fast unified-memory execution on Apple Silicon. | Shares the Python process `<= 1.5 GB` RSS budget (would blow `NFR-1`), fails `ubuntu-latest` CI import checks without mocks, heavier dependency tree. | Deferred as optional adapter behind same interface |
| **C. 7B–11B VLM (e.g., Llama-3.2-11B-Vision / Qwen2.5-VL-7B)** | Slightly higher zero-shot accuracy. | 5–8 GB memory footprint causes severe macOS SSD swap thrashing on 8 GB M1. | Rejected |

---

## 4. Consequences

- **Unconditional Loopback Guardrail (`DEC-001`, `NFR-2`):** `GuardrailsPolicy` validates unconditionally (with **zero** override flag) that `PLA_VLM_URL` (`RuntimeConfig.vlm_base_url`) uses hostname in `{"127.0.0.1", "localhost", "::1"}`, resolves strictly to `ipaddress.is_loopback` (pinning resolved literal loopback IPs to prevent DNS-rebinding TOCTOU), bypasses ambient proxies (`ProxyHandler({})`), and disables HTTP redirects on the client (`follow_redirects=False`), failing fast with `PolicyError` otherwise.
- **M1.1 Zero-VLM Isolation:** M1.1 installs zero AI runtime dependencies and requires zero Ollama daemon running; M1.2 plugs cleanly into Stage 3, 6c, 7, 7b, and the `Agent/Executor` via dependency injection.
