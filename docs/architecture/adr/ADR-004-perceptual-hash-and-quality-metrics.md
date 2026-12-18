# ADR-004: Pinned Perceptual Hash (`phash_dct64_v1`), Canonical Pixel Hash & Quality Metric Formulas

- **Status:** `ACCEPTED`
- **Date:** `2026-12-17`
- **Deciders:** Stakeholder + Architecture Phase
- **Related Specs:** [prd.md §4 FR-1, §5 NFR-3](../../requirements/prd.md), [domain_rules.md §5.2, §7](../../requirements/domain_rules.md), `DEC-028`, `DEC-036`, `DEC-041`, `DEC-049`

---

## 1. Context

`prd.md §4 FR-1` mandates locking **`perceptual_hash_algo_version`** in an Architecture ADR before M1.2 backfills `64-bit perceptual_hash` across 100,000+ `<ARCHIVE_ROOT>` items, and `DEC-036` requires exact deterministic formulas for:
1. Orientation-normalized **`pixel_hash`** (M1.1)
2. **`64-bit perceptual_hash`** & similarity metric (M1.2)
3. Deterministic **`blur`** and **`exposure`** quality checks (M1.2), alongside `Guardrails` clamp bounds (`DEC-036`).

If any hash algorithm changes silently between scans or milestones, persisted hashes become incomparable across `archive_items` and `_inbox/`.

---

## 2. Decision

### 2.1 Canonical `pixel_hash` (M1.1)
- **Supported Inputs:** Standard decoded photos (`.jpg`, `.jpeg`, `.heic`, `.heif`, `.png`, `.tiff`, `.tif`). Never computed on `RAW` or video files (`DEC-028`).
- **Algorithm (`pixel_hash_v1`):**
  1. Decode image with Pillow (+ `pillow-heif`), applying `ImageOps.exif_transpose()` so orientation is normalized to upright display geometry.
  2. If image carries alpha/transparency (`RGBA`, `LA`, `PA`, or `P` with `transparency` info), composite over solid `#000000` black (`RGBA` → `RGB` premultiplied over `(0, 0, 0)`). Convert remaining modes (`L`, `1`, `CMYK`, `I;16`, etc.) deterministically to 8-bit `RGB`.
  3. Compute `SHA-256` over `f"{width}x{height}:".encode("ascii") + rgb_image.tobytes()` and store lowercase 64-char hex digest.
- **Collision Protection:** Including `width x height` prefix guarantees two different aspect ratios with identical flat solid pixel byte counts cannot collide.

### 2.2 Pinned `perceptual_hash` (`perceptual_hash_algo_version = "phash_dct64_v1"`, M1.2)
- **Algorithm (`phash_dct64_v1` — 2D DCT pHash, 64-bit signed integer stored in SQLite `INTEGER` / unsigned `uint64` in memory):**
  1. Load upright RGB image (`exif_transpose` + alpha-over-black, or for valid `RAW`, extract embedded JPEG preview first per `DEC-049`; if `RAW` preview is absent, keep `perceptual_hash = NULL`).
  2. Convert to Rec.601 grayscale (`L`), resize via `Image.Resampling.LANCZOS` to `32x32` float64 matrix.
  3. Compute 2D Type-II DCT via precomputed orthonormal 32×32 DCT basis in pure NumPy (zero `scipy` dependency).
  4. **Exact Pinned Rule (`phash_dct64_v1`):** Extract top-left `8x8` low-frequency coefficients `dct[:8, :8]` (64 coefficients), compute `med = np.median(dct[:8, :8].flatten()[1:])` (median of the 63 AC coefficients so global brightness shifts of the DC `[0, 0]` term do not bias the median), set bit `k ∈ [0..63]` to `1` if `flat[k] > med` else `0`, and pack deterministically using `np.packbits(bits, bitorder="big")` into an 8-byte big-endian `uint64`.
  - **Similarity:** `similarity = 1.0 - (hamming_distance(h1, h2) / 64.0)`.
- **Fast 100k Matching at Query Time (Bounded Buffer):**
  - Store `perceptual_hash` as SQLite 64-bit signed integer (`int64` bit-cast from `uint64`) in `archive_items`.
  - Project `(id, perceptual_hash, format_ext, exif_make, exif_model, width, height, resolved_timestamp)` for images into a compact in-memory NumPy table (~5–6 MB for 100k items, supporting `DEC-051` archived-`RAW` exemption and M1.2 `RAW+JPEG` date matching).
  - Execute vectorized NumPy XOR + byte-lookup `popcount` in **bounded query chunks (`chunk_size <= 32` queries at a time)** against the 100k `uint64` array (`32 × 100,000 × 8 bytes ≈ 25.6 MB` peak scratch buffer, keeping RSS safely `<= 1.5 GB` with `< 5 ms` per chunk).

### 2.3 Deterministic Quality Metrics (M1.2)
- **`blur_laplacian_score` (`blur_laplacian_threshold`, default `100.0`, clamp `[30.0, 250.0]`):**
  1. Start from upright RGB image (`RAW` only when embedded JPEG preview has `max(width, height) >= 1024px` per `DEC-049`).
  2. Downscale-only (`scale = min(1.0, 1024.0 / max(w, h))`, using `LANCZOS` only if `scale < 1.0`, never upscaling `< 1024px` images).
  3. Convert to Rec.601 grayscale `float32` `[0..255]`, apply discrete 3×3 Laplacian kernel `[[0, 1, 0], [1, -4, 1], [0, 1, 0]]` with `reflect` border padding (zero-dependency NumPy slicing), compute sample variance `var(L)` over interior `(H-2)x(W-2)` pixels. Flag `blur` if `var(L) < blur_laplacian_threshold`.
- **`exposure_clip_ratio` (default `0.85`, clamp `[0.70, 0.95]`):**
  1. Convert upright image (same `RAW >= 1024px` guard) to Rec.601 luma `Y = 0.299*R + 0.587*G + 0.114*B` (`uint8` rounded).
  2. `dark_ratio = mean(Y <= 10)`, `bright_ratio = mean(Y >= 245)`.
  3. `clip_ratio = max(dark_ratio, bright_ratio)`. Flag `exposure` if `clip_ratio >= exposure_clip_ratio`.
- **Burst Fallback Exposure Balance (`domain_rules.md §5.2.4`):** Minimize `max(dark_ratio, bright_ratio)` (lower is better).

---

## 3. Options Considered

| Option | Pros | Cons | Verdict |
| :--- | :--- | :--- | :--- |
| **A. DCT pHash (`phash_dct64_v1`) + Pure-NumPy XOR popcount** | Robust against JPEG recompression, resizing, EXIF stripping, and minor color/contrast tweaks from messengers (WhatsApp/Telegram); ~2–4 ms scan across 100k items in `< 4 MB` RAM. | Slightly slower per-image computation than `dHash` (~1–2 ms extra per image). | **Selected** |
| **B. Difference Hash (`dHash` 9×8)** | Extremely fast (`< 0.2 ms`). | Higher false-negative rate on cropped/aspect-adjusted social-media variants and slight shifts; less invariant to brightness curves. | Rejected |
| **C. Vector DB (`FAISS`/`Chroma`/`CLIP` embeddings) for variants** | Semantic similarity. | Heavy memory footprint on 8 GB M1, breaks 64-bit Hamming contract (`DEC-036`), far too slow for 100k backfill within `NFR-1`. | Rejected (kept for Phase 3 semantic search!) |

---

## 4. Consequences

- **Zero Extra Heavy Runtime Deps for Hashing/Quality:** Both `phash_dct64_v1`, `blur`, and `exposure` run in pure **Pillow + NumPy** without requiring `scipy` or `opencv-python` binary bloat (saving ~150+ MB wheel size and simplifying Python `3.12`/`3.14` compatibility).
- **Versioned Backfill Trigger:** Changing `perceptual_hash_algo_version` automatically detects stale hashes in `index_metadata` and triggers incremental re-backfill cleanly.
- **Calibration:** Exact default values (`100.0`, `0.85`, `0.90`, `0.92`) and `[min, max]` clamp bounds remain subject to M1.2 `EVALS.md` calibration before M1.2 sign-off (`DEC-036`).
