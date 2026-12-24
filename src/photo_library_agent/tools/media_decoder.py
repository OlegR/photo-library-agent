"""Deterministic pixel hashing (pixel_hash_v1) and guarded Pillow/HEIF decoding (ADR-004)."""

from __future__ import annotations

import errno
import hashlib
import multiprocessing
import os
import stat
import struct
import warnings
import zlib
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener

from photo_library_agent.errors import ExternalToolError, VolumeIOError
from photo_library_agent.tools.magic_bytes import PHOTO_SELF_CONTAINED_EXTS

MAX_IMAGE_PIXELS_CAP = 100_000_000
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


class CorruptedImageError(ExternalToolError):
    """Raised when a standard image fails decode or exceeds MAX_IMAGE_PIXELS."""


@dataclass(frozen=True, slots=True)
class DecodedImageInfo:
    """Canonical upright RGB image dimensions and pixel_hash_v1 digest."""

    pixel_hash: str
    width: int
    height: int


def is_pixel_hash_supported(ext: str) -> bool:
    """Return True strictly for self-contained photo formats supported by pixel_hash_v1."""
    return ext.lower() in PHOTO_SELF_CONTAINED_EXTS


def compute_pixel_hash_and_dims(path: Path) -> DecodedImageInfo:
    """Decode upright RGB pixels and compute pixel_hash_v1 (ADR-004 §2.1).

    Applies EXIF orientation transposition, composites alpha/transparency over solid
    #000000 black, converts remaining modes to 8-bit RGB, and hashes
    ``f"{width}x{height}:".encode("ascii") + rgb.tobytes()``.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    max_px = Image.MAX_IMAGE_PIXELS or MAX_IMAGE_PIXELS_CAP
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CorruptedImageError(f"Non-regular file cannot be decoded: {path}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return _decode_stream_to_pixel_hash(fh, path, max_px=max_px)
    except OSError as exc:
        if isinstance(exc, CorruptedImageError):
            raise
        if exc.errno in _VOLUME_ERRNOS:
            raise VolumeIOError(f"Volume I/O error decoding {path}: {exc}") from exc
        raise CorruptedImageError(f"Unreadable image file {path}: {exc}") from exc
    except (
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
    ) as exc:
        raise CorruptedImageError(f"Corrupted image payload {path}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _decode_stream_to_pixel_hash(fh: object, path: Path, *, max_px: int) -> DecodedImageInfo:
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        raw_img = Image.open(fh)  # type: ignore[arg-type]
        raw_closed = False
        transposed: Image.Image | None = None
        rgba_img: Image.Image | None = None
        bg_img: Image.Image | None = None
        composited: Image.Image | None = None
        rgb_img: Image.Image | None = None
        try:
            w0, h0 = raw_img.size
            if w0 <= 0 or h0 <= 0:
                raise CorruptedImageError(f"Invalid header dimensions ({w0}x{h0}): {path}")
            if w0 * h0 > max_px:
                raise CorruptedImageError(
                    f"Image exceeds MAX_IMAGE_PIXELS ({w0 * h0} > {max_px}): {path}"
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

            width, height = rgb_img.size
            if width <= 0 or height <= 0 or width * height > max_px:
                raise CorruptedImageError(f"Invalid decoded dimensions ({width}x{height}): {path}")

            digest = hashlib.sha256(f"{width}x{height}:".encode("ascii"))
            digest.update(rgb_img.tobytes())
            return DecodedImageInfo(
                pixel_hash=digest.hexdigest(),
                width=width,
                height=height,
            )
        finally:
            for im in (composited, bg_img, rgba_img, transposed, rgb_img):
                if im is not None:
                    with suppress(Exception):
                        im.close()
            if not raw_closed:
                with suppress(Exception):
                    raw_img.close()


def _decode_worker(path: Path) -> DecodedImageInfo:
    return compute_pixel_hash_and_dims(path)


def decode_pixel_hashes_batch(paths: Sequence[Path]) -> dict[Path, DecodedImageInfo | Exception]:
    """Decode upright RGB pixel_hash_v1 across paths via bounded ProcessPool (TECH_SPEC §5.2)."""
    unique_paths = list(dict.fromkeys(paths))
    results: dict[Path, DecodedImageInfo | Exception] = {}
    if not unique_paths:
        return results

    if len(unique_paths) <= 8:
        for p in unique_paths:
            try:
                results[p] = compute_pixel_hash_and_dims(p)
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
        future_map = {pool.submit(_decode_worker, p): p for p in unique_paths}
        for fut, p in future_map.items():
            try:
                results[p] = fut.result()
            except VolumeIOError:
                raise
            except CorruptedImageError as exc:
                results[p] = exc
    return results
