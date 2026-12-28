"""Deterministic pixel/perceptual hashing & guarded image decoding (ADR-004)."""

from __future__ import annotations

import errno
import hashlib
import io
import multiprocessing
import os
import stat
import struct
import warnings
import zlib
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import numpy as np
import rawpy
from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener

from photo_library_agent.errors import ExternalToolError, VolumeIOError
from photo_library_agent.tools.exiftool_adapter import (
    ExifToolBatchAdapter,
    ExifToolCorruptedFileError,
    ExifToolSystemIOError,
)
from photo_library_agent.tools.magic_bytes import PHOTO_SELF_CONTAINED_EXTS

MAX_IMAGE_PIXELS_CAP = 100_000_000
PHASH_ALGO_VERSION = "phash_dct64_v1"
MAX_HAMMING_CHUNK_SIZE = 32

# Enforce decompression bomb limit before any image decoding (TECH_SPEC §5.2).
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS_CAP
register_heif_opener()

_VOLUME_ERRNOS = frozenset(
    {
        errno.ENOSPC,
        errno.EIO,
        errno.EROFS,
        errno.EACCES,
        errno.EPERM,
        errno.EDQUOT,
        errno.ENXIO,
    }
)

_CATCHABLE_IMAGE_ERRORS = (
    ValueError,
    Image.DecompressionBombError,
    Image.DecompressionBombWarning,
    UnidentifiedImageError,
    SyntaxError,
    EOFError,
    RuntimeError,
    LookupError,
    ArithmeticError,
    TypeError,
    struct.error,
    zlib.error,
)


def _build_dct32_matrix() -> np.ndarray:
    """Build orthonormal 32x32 Type-II DCT basis matrix in pure NumPy."""
    n = np.arange(32, dtype=np.float64)[None, :]
    k = np.arange(32, dtype=np.float64)[:, None]
    basis = np.cos(np.pi * (2.0 * n + 1.0) * k / 64.0)
    scale = np.full((32, 1), np.sqrt(2.0 / 32.0), dtype=np.float64)
    scale[0, 0] = np.sqrt(1.0 / 32.0)
    return np.asarray(basis * scale, dtype=np.float64)


_DCT32_MATRIX = _build_dct32_matrix()
_POPCOUNT_LUT = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)


class CorruptedImageError(ExternalToolError):
    """Raised when an image or embedded RAW preview fails decode or exceeds MAX_IMAGE_PIXELS."""


@dataclass(frozen=True, slots=True)
class DecodedImageInfo:
    """Canonical upright RGB image dimensions, pixel_hash_v1 digest, and optional pHash."""

    pixel_hash: str
    width: int
    height: int
    perceptual_hash_u64: int | None = None


@dataclass(frozen=True, slots=True)
class DecodedPhashInfo:
    """Canonical upright image dimensions and unsigned 64-bit phash_dct64_v1 digest."""

    perceptual_hash_u64: int
    width: int
    height: int


def uint64_to_int64(value: int) -> int:
    """Convert unsigned 64-bit pHash into signed SQLite INTEGER range [-2^63, 2^63-1]."""
    u = value & 0xFFFFFFFFFFFFFFFF
    return u - 0x10000000000000000 if u >= 0x8000000000000000 else u


def int64_to_uint64(value: int) -> int:
    """Convert signed SQLite INTEGER pHash back to unsigned 64-bit integer."""
    return value & 0xFFFFFFFFFFFFFFFF


def is_pixel_hash_supported(ext: str) -> bool:
    """Return True strictly for self-contained photo formats supported by pixel_hash_v1."""
    return ext.lower() in PHOTO_SELF_CONTAINED_EXTS


def _run_guarded_file_decode[T](path: Path, decoder: Callable[[BinaryIO, Path, int], T]) -> T:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    max_px = Image.MAX_IMAGE_PIXELS or MAX_IMAGE_PIXELS_CAP
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CorruptedImageError(f"Non-regular file cannot be decoded: {path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return decoder(fh, path, max_px)
    except OSError as exc:
        if isinstance(exc, CorruptedImageError):
            raise
        if exc.errno in _VOLUME_ERRNOS:
            raise VolumeIOError(f"Volume I/O error decoding {path}: {exc}") from exc
        raise CorruptedImageError(f"Unreadable image file {path}: {exc}") from exc
    except _CATCHABLE_IMAGE_ERRORS as exc:
        raise CorruptedImageError(f"Corrupted image payload {path}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _decode_stream_to_upright_rgb(fh: BinaryIO, label: str | Path, *, max_px: int) -> Image.Image:
    """Decode stream to orientation-normalized 8-bit RGB image with alpha composited over black."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        raw_img = Image.open(fh)
        raw_closed = False
        transposed: Image.Image | None = None
        rgba_img: Image.Image | None = None
        bg_img: Image.Image | None = None
        composited: Image.Image | None = None
        rgb_img: Image.Image | None = None
        try:
            w0, h0 = raw_img.size
            if w0 <= 0 or h0 <= 0:
                raise CorruptedImageError(f"Invalid header dimensions ({w0}x{h0}): {label}")
            if w0 * h0 > max_px:
                raise CorruptedImageError(
                    f"Image exceeds MAX_IMAGE_PIXELS ({w0 * h0} > {max_px}): {label}"
                )

            raw_img.load()
            transposed = ImageOps.exif_transpose(raw_img)
            if transposed is not raw_img:
                raw_img.close()
                raw_closed = True

            has_alpha = transposed.mode in {"RGBA", "LA", "PA"} or (
                transposed.mode == "P" and "transparency" in transposed.info
            )
            if has_alpha:
                rgba_img = transposed.convert("RGBA")
                transposed.close()
                transposed = None
                if not raw_closed:
                    raw_img.close()
                    raw_closed = True

                bg_img = Image.new("RGBA", rgba_img.size, (0, 0, 0, 255))
                composited = Image.alpha_composite(bg_img, rgba_img)
                bg_img.close()
                bg_img = None
                rgba_img.close()
                rgba_img = None

                rgb_img = composited.convert("RGB")
                composited.close()
                composited = None
            elif transposed.mode != "RGB":
                rgb_img = transposed.convert("RGB")
                transposed.close()
                transposed = None
                if not raw_closed:
                    raw_img.close()
                    raw_closed = True
            else:
                rgb_img = transposed
                transposed = None
                if not raw_closed:
                    # Copy so closing raw_img never invalidates standalone RGB pixels.
                    copied = rgb_img.copy()
                    raw_img.close()
                    raw_closed = True
                    rgb_img = copied

            width, height = rgb_img.size
            if width <= 0 or height <= 0 or width * height > max_px:
                raise CorruptedImageError(f"Invalid decoded dimensions ({width}x{height}): {label}")
            return rgb_img
        except Exception:
            for im in (composited, bg_img, rgba_img, transposed, rgb_img):
                if im is not None:
                    with suppress(Exception):
                        im.close()
            if not raw_closed:
                with suppress(Exception):
                    raw_img.close()
            raise


def _compute_phash_from_rgb_image(rgb_img: Image.Image) -> int:
    """Compute pinned phash_dct64_v1 unsigned 64-bit integer from upright RGB image (ADR-004)."""
    gray = rgb_img.convert("L")
    resized: Image.Image | None = None
    try:
        resized = gray.resize((32, 32), Image.Resampling.LANCZOS)
        pixels = np.asarray(resized, dtype=np.float64)
    finally:
        with suppress(Exception):
            gray.close()
        if resized is not None:
            with suppress(Exception):
                resized.close()

    dct = _DCT32_MATRIX @ pixels @ _DCT32_MATRIX.T
    low = dct[:8, :8].reshape(-1)
    med = float(np.median(low[1:]))
    bits = (low > med).astype(np.uint8)
    packed = np.packbits(bits, bitorder="big")
    return int.from_bytes(packed.tobytes(), "big", signed=False)


def _decode_stream_to_pixel_info(
    fh: BinaryIO, path: Path, max_px: int, *, include_phash: bool = False
) -> DecodedImageInfo:
    rgb_img = _decode_stream_to_upright_rgb(fh, path, max_px=max_px)
    try:
        width, height = rgb_img.size
        digest = hashlib.sha256(f"{width}x{height}:".encode("ascii"))
        digest.update(rgb_img.tobytes())
        phash_u64 = _compute_phash_from_rgb_image(rgb_img) if include_phash else None
        return DecodedImageInfo(
            pixel_hash=digest.hexdigest(),
            width=width,
            height=height,
            perceptual_hash_u64=phash_u64,
        )
    finally:
        with suppress(Exception):
            rgb_img.close()


def _decode_stream_to_phash_info(fh: BinaryIO, label: str | Path, max_px: int) -> DecodedPhashInfo:
    rgb_img = _decode_stream_to_upright_rgb(fh, label, max_px=max_px)
    try:
        width, height = rgb_img.size
        return DecodedPhashInfo(
            perceptual_hash_u64=_compute_phash_from_rgb_image(rgb_img),
            width=width,
            height=height,
        )
    finally:
        with suppress(Exception):
            rgb_img.close()


def compute_pixel_hash_and_dims(path: Path, *, include_phash: bool = False) -> DecodedImageInfo:
    """Decode upright RGB pixels and compute pixel_hash_v1 (+ optional phash_dct64_v1)."""
    return _run_guarded_file_decode(
        path,
        lambda fh, p, max_px: _decode_stream_to_pixel_info(
            fh, p, max_px, include_phash=include_phash
        ),
    )


def compute_phash_dct64_v1(path: Path) -> DecodedPhashInfo:
    """Compute pinned phash_dct64_v1 u64 hash and dims for a self-contained photo."""
    return _run_guarded_file_decode(path, _decode_stream_to_phash_info)


def compute_phash_from_bytes(data: bytes, source_label: str | Path = "<bytes>") -> DecodedPhashInfo:
    """Decode in-memory JPEG/image bytes cleanly with DecompressionBomb protection."""
    max_px = Image.MAX_IMAGE_PIXELS or MAX_IMAGE_PIXELS_CAP
    try:
        with io.BytesIO(data) as bio:
            return _decode_stream_to_phash_info(bio, source_label, max_px)
    except (*_CATCHABLE_IMAGE_ERRORS, OSError) as exc:
        raise CorruptedImageError(
            f"Corrupted embedded preview payload {source_label}: {exc}"
        ) from exc


def _extract_rawpy_thumb(raw_path: Path, *, max_px: int) -> tuple[DecodedPhashInfo | None, bool]:
    """Try LibRaw embedded thumbnail extraction. Returns (info_or_none, format_unsupported)."""
    try:
        with rawpy.imread(str(raw_path)) as raw:
            thumb = raw.extract_thumb()
    except rawpy.LibRawNoThumbnailError:
        return None, False
    except rawpy.LibRawFileUnsupportedError:
        return None, True
    except (rawpy.LibRawDataError, rawpy.LibRawIOError, rawpy.LibRawError, OSError) as exc:
        raise CorruptedImageError(f"Corrupted RAW container {raw_path}: {exc}") from exc

    if thumb.format == rawpy.ThumbFormat.JPEG:
        return compute_phash_from_bytes(bytes(thumb.data), raw_path), False
    if thumb.format == rawpy.ThumbFormat.BITMAP:
        arr = np.asarray(thumb.data)
        if arr.ndim != 3 or arr.shape[2] < 3:
            raise CorruptedImageError(f"Unsupported RAW bitmap thumbnail shape for {raw_path}")
        if arr.shape[0] * arr.shape[1] > max_px:
            raise CorruptedImageError(f"RAW bitmap thumbnail exceeds MAX_IMAGE_PIXELS: {raw_path}")
        rgb_img = Image.fromarray(np.asarray(arr[:, :, :3], dtype=np.uint8), mode="RGB")
        try:
            w, h = rgb_img.size
            return (
                DecodedPhashInfo(
                    perceptual_hash_u64=_compute_phash_from_rgb_image(rgb_img),
                    width=w,
                    height=h,
                ),
                False,
            )
        finally:
            with suppress(Exception):
                rgb_img.close()
    raise CorruptedImageError(f"Unsupported RAW thumbnail format {thumb.format} in {raw_path}")


def extract_raw_preview_and_phash(
    raw_path: Path, *, exiftool: ExifToolBatchAdapter | None = None
) -> DecodedPhashInfo | None:
    """Extract embedded RAW JPEG/bitmap preview and compute pHash without Bayer demosaic.

    Returns ``None`` strictly when the RAW file is valid and has no embedded preview (DEC-049).
    Raises ``CorruptedImageError`` when the RAW file or embedded preview payload is corrupt, and
    propagates ``VolumeIOError`` on underlying filesystem/device I/O failure.
    """
    try:
        lst = raw_path.lstat()
    except OSError as exc:
        if exc.errno in _VOLUME_ERRNOS:
            raise VolumeIOError(f"Volume I/O error stating RAW file {raw_path}: {exc}") from exc
        raise CorruptedImageError(f"Unreadable RAW file {raw_path}: {exc}") from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise CorruptedImageError(f"Refusing non-regular or symlink RAW path: {raw_path}")

    max_px = Image.MAX_IMAGE_PIXELS or MAX_IMAGE_PIXELS_CAP
    owns_adapter = exiftool is None
    adapter = exiftool if exiftool is not None else ExifToolBatchAdapter()
    try:
        try:
            preview_bytes = adapter.extract_raw_preview(raw_path)
        except ExifToolSystemIOError:
            raise
        except ExifToolCorruptedFileError as exc:
            raise CorruptedImageError(str(exc)) from exc
        if preview_bytes is not None:
            return compute_phash_from_bytes(preview_bytes, raw_path)
        info, _unsupported = _extract_rawpy_thumb(raw_path, max_px=max_px)
        return info
    finally:
        if owns_adapter:
            adapter.close()


def iter_hamming_similarity_chunks(
    queries_u64: np.ndarray,
    corpus_u64: np.ndarray,
    *,
    chunk_size: int = MAX_HAMMING_CHUNK_SIZE,
) -> Iterator[tuple[int, np.ndarray]]:
    """Yield (start_row, similarity_chunk) in [0.0, 1.0] with bounded scratch buffer."""
    if chunk_size < 1 or chunk_size > MAX_HAMMING_CHUNK_SIZE:
        raise ValueError(
            f"chunk_size must be in [1, {MAX_HAMMING_CHUNK_SIZE}] to bound RSS; got {chunk_size}"
        )
    q = np.asarray(queries_u64, dtype=np.uint64).ravel()
    c = np.asarray(corpus_u64, dtype=np.uint64).ravel()
    n_q = q.shape[0]
    n_c = c.shape[0]
    if n_q == 0:
        return
    if n_c == 0:
        for start in range(0, n_q, chunk_size):
            stop = min(start + chunk_size, n_q)
            yield start, np.empty((stop - start, 0), dtype=np.float32)
        return

    for start in range(0, n_q, chunk_size):
        q_chunk = q[start : start + chunk_size]
        xor = np.bitwise_xor(q_chunk[:, None], c[None, :])
        bytes_view = xor.view(np.uint8).reshape(q_chunk.shape[0], n_c, 8)
        distances = _POPCOUNT_LUT[bytes_view].sum(axis=2, dtype=np.uint8)
        sim_chunk = 1.0 - (distances.astype(np.float32) / np.float32(64.0))
        yield start, sim_chunk


def chunked_hamming_similarity(
    queries_u64: np.ndarray,
    corpus_u64: np.ndarray,
    *,
    chunk_size: int = MAX_HAMMING_CHUNK_SIZE,
) -> np.ndarray:
    """Compute pairwise Hamming similarity matrix [0.0, 1.0] using bounded chunk_size <= 32."""
    q = np.asarray(queries_u64, dtype=np.uint64).ravel()
    c = np.asarray(corpus_u64, dtype=np.uint64).ravel()
    out = np.empty((q.shape[0], c.shape[0]), dtype=np.float32)
    for start, sim_chunk in iter_hamming_similarity_chunks(q, c, chunk_size=chunk_size):
        out[start : start + sim_chunk.shape[0], :] = sim_chunk
    return out


def _decode_pixel_only_worker(path: Path) -> DecodedImageInfo:
    return compute_pixel_hash_and_dims(path, include_phash=False)


def _decode_pixel_and_phash_worker(path: Path) -> DecodedImageInfo:
    return compute_pixel_hash_and_dims(path, include_phash=True)


def _decode_phash_worker(path: Path) -> DecodedPhashInfo:
    return compute_phash_dct64_v1(path)


def _run_bounded_batch[T](
    paths: Sequence[Path],
    worker_fn: Callable[[Path], T],
) -> dict[Path, T | Exception]:
    unique_paths = list(dict.fromkeys(paths))
    results: dict[Path, T | Exception] = {}
    if not unique_paths:
        return results

    if len(unique_paths) <= 8:
        for p in unique_paths:
            try:
                results[p] = worker_fn(p)
            except VolumeIOError:
                raise
            except CorruptedImageError as exc:
                results[p] = exc
        return results

    workers = min(4, os.cpu_count() or 1)
    mp_ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(
        max_workers=workers,
        mp_context=mp_ctx,
        max_tasks_per_child=200,
    ) as pool:
        future_map = {pool.submit(worker_fn, p): p for p in unique_paths}
        for fut, p in future_map.items():
            try:
                results[p] = fut.result()
            except VolumeIOError:
                raise
            except CorruptedImageError as exc:
                results[p] = exc
    return results


def decode_pixel_hashes_batch(
    paths: Sequence[Path], *, include_phash: bool = False
) -> dict[Path, DecodedImageInfo | Exception]:
    """Decode upright RGB pixel_hash_v1 (+ optional phash_dct64_v1) via bounded ProcessPool."""
    worker = _decode_pixel_and_phash_worker if include_phash else _decode_pixel_only_worker
    return _run_bounded_batch(paths, worker)


def decode_phash_batch(paths: Sequence[Path]) -> dict[Path, DecodedPhashInfo | Exception]:
    """Compute pinned phash_dct64_v1 across self-contained photos via bounded ProcessPool."""
    return _run_bounded_batch(paths, _decode_phash_worker)
