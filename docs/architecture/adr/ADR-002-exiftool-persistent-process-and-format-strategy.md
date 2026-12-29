# ADR-002: Persistent ExifTool Process, Pure-Python Magic-Bytes Inspection & Media Decoder Stack

- **Status:** `ACCEPTED`
- **Date:** `2026-12-17`
- **Deciders:** Stakeholder + Architecture Phase
- **Related Specs:** [domain_rules.md §2.1, §4.1, §4.3](../../requirements/domain_rules.md), `DEC-008`, `DEC-028`, `DEC-030`, `DEC-031`, `DEC-046`, `DEC-048`

---

## 1. Context

Phase 1 supports 18 strict media extensions (11 photos, 7 videos) plus `.xmp` sidecars (`DEC-031`), enforces strict container-vs-extension magic-bytes validation (`DEC-046`), executes lossless metadata write-back via `exiftool` with `.png`/`.3gp` fallback (`DEC-030`) while never invoking `exiftool` on `RAW` or `.avi`/`.mpg`/`.mpeg` (`DEC-048`), computes orientation-normalized `pixel_hash` on standard decoded images within `<= 15 min` for 100k items (`DEC-028`), and extracts video keyframes in M1.2.

Spawning a new `exiftool` Perl subprocess per file (`100,000` spawns) would take hours and fail `NFR-1`. Likewise, relying on `libmagic` C bindings introduces brittle Homebrew/apt system-package drift across macOS and Ubuntu CI.

---

## 2. Decision

1. **Metadata Extraction & Write-Back — Persistent `ExifToolBatchAdapter` (`-stay_open True -@ -`):**
   - Start with **one** long-lived `exiftool` process in the coordinator feeding `-q` quiet-batch chunks (up to 64 paths per `-execute`, including batched `-b -PreviewImage -JpgFromRaw` via `extract_raw_previews_batch` giving 72× speedup on DNGs; restarting on hang and falling back single-file only on actual stderr/error), reserving a reused `<= 4`-worker `spawn` `ProcessPoolExecutor` (`open_decode_pool()`) strictly for `Pillow`/`pillow-heif` decoding.
   - **Arg-Injection & Control-Char Guard:** Every file path passed to `ExifTool` MUST be canonicalized to an absolute POSIX path (`/...`, never starting with `-` or `@`), and any path containing `\n`, `\r`, or `\0` is strictly blocked from `-@ -` line streaming (falling back to single-file `execve` `subprocess.run` without shell, while Stage 8 staged writes always operate on UUIDv4 `.tmp_staging/<item_id>.<ext>` paths). Map `-G1` group-prefixed keys (`ExifIFD:*`, `IFD0:*`, `XMP-photoshop:*`, `QuickTime:*`, `RIFF:*`) cleanly and read `stderr` asynchronously alongside `-execute<id>` sentinels.
   - Enforce per-file timeout + worker restart on hang, and strictly classify `exiftool` stderr/exit codes into: (a) unsupported tag/container (`DEC-030` `.png`/`.3gp` `.xmp` fallback), (b) per-file structural corruption (`_review/corrupted/`), and (c) system/volume I/O errors (`ENOSPC`, `EACCES`, `EROFS`, `EIO` → immediate abort).
2. **Stage 1 Container / Magic-Bytes Prefilter — Lightweight Pure-Python 4 KB Inspector:**
   - Implement a compact (~60-line) zero-C-dependency 4 KB header prefilter (`magic_bytes.py`) catching 0-byte files, obvious format disguises (`RIFF....WEBP`, `GIF87a`/`GIF89a`, `1A 45 DF A3` MKV, PNG-saved-as-JPEG, JPEG-saved-as-PNG/TIFF), basic ISO BMFF `ftyp` family brands (`heic`/`mif1` vs `qt  `/`mp4*`/`3gp*`), non-RIFF `.avi`, non-MPEG `.mpg`/`.mpeg`, and malformed XML `.xmp` (`defusedxml` / entity-disabled parser).
   - Delegate deep TIFF/RAW format discrimination (`FileTypeExtension` / `DNGVersion` per `DEC-046`) and structural container validation to the already-mandatory Stage 1 `ExifToolBatchAdapter` and Stage 2 `Pillow`/`pillow-heif` calls rather than maintaining custom binary chunk/IFD parsers in Python.
3. **Standard Image Decoder (`pixel_hash`, `width/height`, M1.2 `perceptual_hash`, `blur`/`exposure`):**
   - **Pillow** (`PIL`) + **`pillow-heif`** (`register_heif_opener()`) for `.jpg`, `.jpeg`, `.png`, `.tiff`, `.tif`, `.heic`, `.heif`.
   - Enforce explicit `Image.MAX_IMAGE_PIXELS = 100_000_000` (100 MP decompression-bomb guard; oversized/bomb images isolate to `_review/corrupted/`), apply `ImageOps.exif_transpose()` before pixel hashing/analysis, composite RGBA/LA/P+transparency strictly over solid `#000000` black (`domain_rules.md §5.2.2`), and immediately call `img.close()` across a reused `<= 4`-worker `spawn` `open_decode_pool()` (`max_tasks_per_child` omitted on Python 3.14 macOS to prevent worker-recycle deadlocks; verified `839 MB` peak RSS across 100k files).
4. **RAW Embedded Preview Extraction (without Full Bayer Demosaic):**
   - Extract embedded JPEG preview + sensor `ImageWidth`/`ImageHeight` via `exiftool -b -PreviewImage` / `-JpgFromRaw` (or `rawpy` fallback strictly for embedded thumb extraction when `exiftool` preview tags are absent, never calling `postprocess()` Bayer demosaic per `DEC-028`).
5. **M1.2 Video Keyframe Extraction:**
   - System `ffmpeg` / `ffprobe` (`subprocess` with strict timeouts, canonical absolute paths preceded by `--` and control-char validation) invoked **only in M1.2** on `day_approx` / `month_approx` / `year_approx` videos to extract up to 1–3 representative JPEG keyframes at `10% / 50%` duration into memory/temp buffer (falling back cleanly to `midday` bucket if extraction fails per `domain_rules.md §4.4`).

---

## 3. Options Considered

| Area | Selected | Alternative | Reason Rejected |
| :--- | :--- | :--- | :--- |
| **Metadata I/O** | `exiftool -stay_open` | Pure-Python `piexif`/`mutagen` + per-file `exiftool` | Pure-Python lacks full Apple `Keys:CreationDate`, `ContentIdentifier`, `RIFF`, HEIC, and RAW tag parity; per-file spawn fails `NFR-1`. |
| **Magic-Bytes** | Pure-Python header/brand parser | `python-magic` (`libmagic`) | `libmagic` C library behaves inconsistently across macOS Homebrew vs Linux apt versions and misclassifies ISO BMFF brands (`heic` vs `mp4` vs `mov` vs `3gp`) or TIFF-based RAWs (`.nef`/`.arw`/`.dng`). |
| **XML `.xmp` Parsing** | Restricted XML parser + `exiftool` `.xmp` write | Regex XML patching | Regex corrupts multi-value namespaces/Ratings; `exiftool` preserves existing XMP tags (`Rating`, `Subject`) cleanly (`DEC-029`). |
| **RAW Handling** | Embedded JPEG preview + `exiftool` | Full `rawpy.postprocess()` demosaic | Violates `DEC-028` SLA (`<= 15 min` & `<= 1.5 GB` RSS) and misrepresents underexposed `RAW` negatives (`DEC-049`). |

---

## 4. Consequences

- **M1.1 Prerequisites:** Only Python dependencies (`pillow`, `pillow-heif`, etc.) + `exiftool` (already installed at `13.59`) are required for M1.1. `ffmpeg`/`ffprobe` (and installing `ffmpeg` in GitHub Actions CI) is deferred strictly to **M1.2** (`M1.1` builds zero `ffmpeg` stub wrappers or CI setup).
- **CI Compatibility:** Both `ubuntu-latest` (`apt install libimage-exiftool-perl ffmpeg e2fsprogs` in PR gate `ci.yml`, plus loopback `ext4 -O casefold` APFS-parity pass) and `macos-15` (`brew install exiftool ffmpeg` in local M1 gate `./scripts/local_verify.sh` and off-peak/release `macos-ci.yml`) support the exact same binary interface cleanly.
- **Security:** Disabling XML DTDs/external entity expansion (`defusedxml` or explicit `XMLParser` guard) prevents XXE vulnerabilities when scanning untrusted third-party `.xmp` sidecars from external dumps.
