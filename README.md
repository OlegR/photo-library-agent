# Photo Library Organizer Agent (`photo-agent`)

Local-first deterministic & VLM-assisted organizer for personal photo and video libraries (`~100,000+` assets), built with strict data-loss prevention, crash-safe staging transactions, Apple Photos/Google Photos sync protection, and loopback-only local AI (`Ollama`).

## Key Capabilities (Milestone 1.2)
- **Read-Only Archive Indexing & Incremental Rescans:** Scans `<ARCHIVE_ROOT>` (`--library`) read-only into SQLite WAL (`library.db` `schema_version=2`) with `pixel_hash_v1` and perceptual hash (`phash_dct64_v1`) support, keeping `<ARCHIVE_ROOT>` strictly protected (`DEC-037` non-overwriting moves).
- **Zero-Data-Loss 8-Stage Ingestion Pipeline:**
  - Magic-bytes inspection (`jpg`/`jpeg`, `heic`/`heif`, `png`, `tiff`/`tif`, `cr2`/`nef`/`arw`/`dng`, `mp4`, `mov`, `m4v`, `3gp`, `avi`, `mpg`, `mpeg`, paired `.xmp` sidecars) + `_review/unsupported/` and `_review/corrupted/` isolation.
  - Exact SHA-256 & upright RGB pixel deduplication + EXIF completeness scoring (`0..5`).
  - Date resolution hierarchy (`EXIF` -> filename parser -> manual `--use-mtime` -> approx `day_approx`/`month_approx`/`year_approx` + `_needs_date/` queue).
  - Cross-folder/archive `RAW+JPEG` detection, global `phash_dct64_v1` near-variant grouping, burst grouping with 2-frame tournament keeper selection, clutter filtering (`screenshot`, `photo_of_screen`, `receipt`, `document`, `meme`), quality checks (`blur`, `exposure`, `bad_framing`, `DEC-049` `RAW >= 1024px` guard), and `FFmpeg` video keyframe `approx` time-of-day estimation.
  - Two-phase preview/confirm `DryRunPlan` (`plan_token`, `24h` TTL, full `source_scope` staleness verification) and crash-recoverable `staging_journal` (`PLANNED` -> `PRE_HASH_SAVED` -> `STAGED_METADATA_WRITTEN` -> `ARCHIVED`/`QUARANTINED`/`NEEDS_DATE`) with `Crash-Reconcile First`.
- **Safe Local VLM & Interactive ReAct Chat (`photo-agent chat`):**
  - Strictly loopback `http://127.0.0.1:11434` (`localhost` / `::1`) Ollama integration with ambient proxy bypass, HTTP redirect blocking, DNS-rebinding pinning, and `<untrusted_metadata>` prompt-injection fencing.
  - Default local model: **`gemma3:4b`** (3.4 GB Q4; `0%` VLM error rate, fixed 256 SigLIP tokens, unloaded cleanly with `keep_alive=0` after batch stages; subject to Gemma Terms of Use).
  - Zero destructive delete/shell tools exposed to the LLM; write actions (`execute_plan`, `commit_preference_change`) require explicit human confirmation in CLI.

## Clean-Start Setup (macOS / Linux)

> [!WARNING]
> **Supply-Chain Security Notice:** Install system binaries **only** from official upstream channels (`https://brew.sh`, `https://docs.astral.sh/uv/`, `https://ollama.com`). Never run unverified `curl | sh` snippets, third-party Homebrew taps (`brew tap` should list no unapproved 3rd-party repos), or unofficial community model weights (`user/model`). Use **`ExifTool >= 13.68`** (`CVE-2026-151084` patched) and **`Ollama >= 0.17.1+`**. Verify binaries & model provenance after install:
> - `which exiftool ffmpeg uv`, `codesign -dv $(which exiftool)`, `shasum -a 256 $(which exiftool)`
> - `lsof -nP -iTCP:11434 -sTCP:LISTEN` (must bind strictly to `127.0.0.1`)
> - `ollama show gemma3:4b --modelfile` (verify clean digest & license notice; `gemma3:4b` uses Gemma Terms of Use)

### 1. System Dependencies
On **macOS** (official Homebrew `homebrew/core` formulas; `ExifTool >= 13.68`):
```bash
brew install exiftool ffmpeg
```
On **Ubuntu/Debian Linux**:
```bash
sudo apt-get update && sudo apt-get install -y libimage-exiftool-perl ffmpeg
```
Optional (for local AI clutter, framing, burst keeper, `approx` bucket, and `photo-agent chat`):
```bash
# Install Ollama (>= 0.17.1+) from https://ollama.com and pull an official model:
ollama pull gemma3:4b
```

### 2. Python Package & Environment (`uv` + Lockfile)
Install `uv` from `https://docs.astral.sh/uv/` (`Python >= 3.12`), then sync strictly from the pinned lockfile:
```bash
git clone https://github.com/OlegReshetnyak/photo-library-agent.git
cd photo-library-agent
uv sync --locked
```
Optional global CLI install from local source:
```bash
uv tool install .
```

### 3. Configure Workspace & Run
```bash
# Save workspace paths once (~/.config/photo-library-agent/profile.json)
# SQLite library.db state is auto-managed inside OS app-data unless --data-dir is passed
uv run photo-agent setup --library ~/Pictures/PhotoLibrary --incoming ~/Pictures/NewPhotos --tz +02:00

# Inspect resolved config read-only
uv run photo-agent config show

# 1. Index existing archive read-only (+ M1.2 perceptual hashes)
uv run photo-agent index --backfill-phash

# 2. Preview & execute safe _inbox/ ingestion
uv run photo-agent ingest          # generates DryRunPlan + plan_token (no mutations)
uv run photo-agent apply <TOKEN>   # executes verified plan

# 3. Inspect & resolve undated items
uv run photo-agent needs-date list
uv run photo-agent needs-date resolve --ids <ID> --assign-date 2024:06:15

# 4. Tune Guardrails-clamped preferences or launch local assistant chat
uv run photo-agent prefs show
uv run photo-agent chat
```

## CLI Quick Reference & Exit Codes

- Global flags: `--library`, `--archive-root` (alias), `--incoming`, `--staging-root` (alias), `--data-dir`, `--profile`
- Environment variables: `PLA_LIBRARY` (`PLA_ARCHIVE_ROOT`), `PLA_INCOMING` (`PLA_STAGING_ROOT`), `PLA_DATA_DIR` (or `XDG_DATA_HOME`), `PLA_PROFILE` (or `XDG_CONFIG_HOME`), `PLA_VLM_URL` (loopback only), `PLA_VLM_MODEL` (default `gemma3:4b`), `PLA_VLM_ENABLED` (`1`/`0`/`true`/`false`)
- Structured JSON output: pass `--json` to `setup`, `config show`, `reconcile`, `index`, `ingest`, `apply`, `needs-date list`, `needs-date resolve`, `prefs show`, `prefs set`, `prefs reset`
- Exit codes:
  - `0` — Success
  - `2` — Policy / validation / workspace configuration error (`PolicyError`, invalid options)
  - `3` — Workspace `.agent.lock` already held by another writer (`LockBusyError`)
  - `4` — Runtime abort (`PlanStaleError`, `ConflictAbortError`, missing `exiftool`/`ffmpeg` or unreachable Ollama `ExternalToolError`)
  - `5` — System / Volume I/O failure (`ENOSPC`, `EIO`, `EROFS`, `EACCES`, `EPERM`, `EDQUOT`, `ENXIO`)

## Architecture & Development Verification
Layered DAG (`cli` / `agent` -> `core` -> `pipeline` -> `guardrails` -> `db` / `tools`):
- Full technical specifications: [TECH_SPEC.md](docs/architecture/TECH_SPEC.md), [DIAGRAMS.md](docs/architecture/DIAGRAMS.md), [EVALS.md](docs/architecture/EVALS.md), and [USER_GUIDE.md](docs/USER_GUIDE.md).
- Run local verification (unit + integration tests, ruff, mypy strict, privacy guard):
```bash
./scripts/local_verify.sh
```
- Run offline M1.2 Track A–E VLM & threshold sweep benchmark:
```bash
uv run python scripts/run_evals.py --generate-synthetic --models gemma3:4b
```

## Verified Benchmarks (Apple Silicon M1, 8 GB RAM)
- **100,000-file `index --backfill-phash`:** `47.70s` engine (`48.54s` wall, peak RSS `839.0 MB` <= `1.5 GB`); unchanged rescan `27.27s` (`844.9 MB` max RSS <= `30s` SLA).
- **316-item Track A–E Evaluation (`gemma3:4b`, `0.0%` VLM errors, `105.23 MB` Python RSS):**
  - Track A (Clutter + TV hard negatives): `97.1%` Precision / `100.0%` Recall
  - Track B (Low Quality + `DEC-049` RAW `>=1024px`): `100.0%` Precision / `84.9%` Recall
  - Track C (Global Variants `phash_dct64_v1`): `100.0%` Precision / `100.0%` Recall
  - Track D (Burst Keeper, pairwise `<= 2` tournament): `87.5%` Accuracy
  - Track E (`approx` Time-of-Day + `FFmpeg` `.mp4` keyframes): `92.0%` Adjacent / `82.0%` Exact

## License & Third-Party Notices
Source code is licensed under the MIT License ([LICENSE](LICENSE)). Redistributable dependency obligations (`ODbL v1.0` for `timezonefinder-data`, `LGPL`/`GPL` bundled wheel codecs for `pillow-heif`/`rawpy`, and external CLI tools) are documented in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

