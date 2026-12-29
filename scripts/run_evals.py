#!/usr/bin/env python3
"""Offline M1.2 VLM/LLM evaluation, threshold calibration & RSS benchmark (EVALS.md §4)."""

from __future__ import annotations

import argparse
import contextlib
import gc
import json
import os
import statistics
import struct
import subprocess
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from photo_library_agent.config import DEFAULT_VLM_BASE_URL, validate_loopback_http_url
from photo_library_agent.errors import PolicyError
from photo_library_agent.guardrails import CLAMP_BOUNDS, DEFAULT_PREFERENCES
from photo_library_agent.tools.magic_bytes import PHOTO_EXTS, RAW_EXTS, VIDEO_EXTS
from photo_library_agent.tools.media_decoder import (
    chunked_hamming_similarity,
    compute_phash_dct64_v1,
    compute_quality_metrics,
    encode_image_for_vlm,
    encode_jpeg_bytes_for_vlm,
    extract_raw_preview_and_phash,
)
from photo_library_agent.tools.video_adapter import VideoAdapter
from photo_library_agent.tools.vlm_provider import (
    BurstFrameInput,
    LocalModelProvider,
    OllamaModelAdapter,
    VlmDayBucket,
    VLMProviderError,
)

try:
    import resource
except ImportError:  # pragma: no cover
    resource = None  # type: ignore[assignment]

_DAY_BUCKETS: tuple[VlmDayBucket, ...] = ("morning", "midday", "sunset", "evening", "night")
_BUCKET_INDEX: dict[str, int] = {b: i for i, b in enumerate(_DAY_BUCKETS)}
_CLUTTER_CATEGORIES = {"screenshot", "photo_of_screen", "receipt", "document", "meme"}


@dataclass(frozen=True, slots=True)
class TrackScore:
    """Binary classification score summary."""

    tp: int
    fp: int
    tn: int
    fn: int
    precision: float
    recall: float
    f1: float


def _binary_metrics(preds: Sequence[bool], truth: Sequence[bool]) -> TrackScore:
    tp = sum(1 for p, t in zip(preds, truth, strict=True) if p and t)
    fp = sum(1 for p, t in zip(preds, truth, strict=True) if p and not t)
    tn = sum(1 for p, t in zip(preds, truth, strict=True) if not p and not t)
    fn = sum(1 for p, t in zip(preds, truth, strict=True) if not p and t)
    precision = tp / (tp + fp) if (tp + fp) > 0 else (1.0 if fn == 0 else 0.0)
    recall = tp / (tp + fn) if (tp + fn) > 0 else 1.0
    f1 = 2 * precision * recall / (precision + recall) if (precision + recall) > 0 else 0.0
    return TrackScore(tp=tp, fp=fp, tn=tn, fn=fn, precision=precision, recall=recall, f1=f1)


def _peak_rss_mb() -> float:
    if resource is None:
        return 0.0
    raw = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    rss_bytes = raw if sys.platform == "darwin" else raw * 1024.0
    return rss_bytes / (1024.0 * 1024.0)


def _load_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # pragma: no cover
        return ImageFont.load_default()


def _dng_with_preview(path: Path, rgb_img: Image.Image) -> None:
    """Write valid TIFF+DNGVersion carrying embedded SubIFD JPEG PreviewImage."""
    buf = __import__("io").BytesIO()
    rgb_img.save(buf, format="JPEG", quality=88)
    jpeg_bytes = buf.getvalue()
    w, h = 16, 12
    raw_pixels = b"\x40" * (w * h)
    pw, ph = rgb_img.size
    ifd0_count = 12
    ifd0_start = 8
    subifd_offset = ifd0_start + 2 + ifd0_count * 12 + 4
    subifd_count = 9
    raw_offset = subifd_offset + 2 + subifd_count * 12 + 4
    jpeg_offset = raw_offset + len(raw_pixels)

    def _entry(tag: int, typ: int, cnt: int, val_or_bytes: int | bytes) -> bytes:
        if isinstance(val_or_bytes, int):
            return struct.pack("<HHII", tag, typ, cnt, val_or_bytes)
        return struct.pack("<HHI", tag, typ, cnt) + val_or_bytes.ljust(4, b"\x00")

    ifd0 = (
        struct.pack("<H", ifd0_count)
        + b"".join(
            [
                _entry(254, 4, 1, 0),
                _entry(256, 4, 1, w),
                _entry(257, 4, 1, h),
                _entry(258, 3, 1, 8),
                _entry(259, 3, 1, 1),
                _entry(262, 3, 1, 1),
                _entry(273, 4, 1, raw_offset),
                _entry(277, 3, 1, 1),
                _entry(278, 4, 1, h),
                _entry(279, 4, 1, len(raw_pixels)),
                _entry(330, 4, 1, subifd_offset),
                _entry(50706, 1, 4, b"\x01\x04\x00\x00"),
            ]
        )
        + struct.pack("<I", 0)
    )
    subifd = (
        struct.pack("<H", subifd_count)
        + b"".join(
            [
                _entry(254, 4, 1, 1),
                _entry(256, 4, 1, pw),
                _entry(257, 4, 1, ph),
                _entry(259, 3, 1, 7),
                _entry(262, 3, 1, 6),
                _entry(273, 4, 1, jpeg_offset),
                _entry(277, 3, 1, 3),
                _entry(278, 4, 1, ph),
                _entry(279, 4, 1, len(jpeg_bytes)),
            ]
        )
        + struct.pack("<I", 0)
    )
    path.write_bytes(
        b"II*\x00" + struct.pack("<I", ifd0_start) + ifd0 + subifd + raw_pixels + jpeg_bytes
    )


def _create_synthetic_mp4(path: Path, frame_img: Image.Image) -> bool:
    """Render a 1s MP4 clip from a representative PIL frame using ffmpeg if available."""
    if path.is_symlink() or path.parent.is_symlink():
        return False
    tmp_png = path.with_suffix(".tmp_frame.png")
    if tmp_png.is_symlink():
        return False
    frame_img.save(tmp_png, format="PNG")
    abs_png = os.path.abspath(os.fspath(tmp_png))
    abs_out = os.path.abspath(os.fspath(path))
    if any(ch in abs_png or ch in abs_out for ch in ("\n", "\r", "\0")):
        tmp_png.unlink(missing_ok=True)
        return False
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-protocol_whitelist",
                "file",
                "-y",
                "-loop",
                "1",
                "-i",
                abs_png,
                "-t",
                "1",
                "-pix_fmt",
                "yuv420p",
                "-vf",
                "scale=320:240",
                abs_out,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return proc.returncode == 0 and path.exists()
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        tmp_png.unlink(missing_ok=True)


def _draw_landscape(
    seed: int, size: tuple[int, int] = (768, 576), mode: str = "midday"
) -> Image.Image:
    rng = np.random.default_rng(seed * 9973 + 17)
    w, h = size
    palettes = {
        "morning": ((185, 215, 245), (255, 232, 170), (75, 130, 75), (255, 240, 180)),
        "midday": ((85, 165, 245), (145, 205, 255), (50, 145, 65), (255, 250, 210)),
        "sunset": ((255, 110, 55), (255, 185, 75), (45, 50, 40), (255, 90, 20)),
        "evening": ((40, 50, 105), (90, 75, 135), (20, 25, 35), (255, 210, 120)),
        "night": ((8, 12, 26), (16, 22, 48), (10, 14, 22), (245, 245, 220)),
    }
    sky_top, sky_bot, ground, orb_col = palettes[mode]
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    horizon = int(h * 0.58)
    for y in range(horizon):
        t = y / max(1, horizon - 1)
        arr[y, :] = [int(sky_top[c] * (1 - t) + sky_bot[c] * t) for c in range(3)]
    arr[horizon:, :] = ground
    img = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(img)

    # Sky orb (high sun in midday, low horizon sun in sunset, crisp moon in night)
    orb_y = {
        "morning": int(h * 0.42),
        "midday": int(h * 0.18),
        "sunset": int(h * 0.54),
        "evening": int(h * 0.52),
        "night": int(h * 0.20),
    }[mode]
    orb_x = int(rng.integers(int(w * 0.2), int(w * 0.8)))
    orb_r = 26 if mode != "sunset" else 38
    draw.ellipse([orb_x - orb_r, orb_y - orb_r, orb_x + orb_r, orb_y + orb_r], fill=orb_col)

    if mode == "night":
        for _ in range(35):
            sx = int(rng.integers(10, w - 10))
            sy = int(rng.integers(10, horizon - 10))
            draw.rectangle([sx, sy, sx + 2, sy + 2], fill=(245, 245, 255))
        # Lit warm building windows so scene stays visually structured, not accidental black
        bx = int(rng.integers(int(w * 0.15), int(w * 0.65)))
        draw.rectangle([bx, horizon - 45, bx + 110, h - 25], fill=(24, 28, 42))
        for wx in range(bx + 14, bx + 95, 28):
            for wy in range(horizon - 28, h - 45, 32):
                draw.rectangle([wx, wy, wx + 16, wy + 18], fill=(255, 215, 110))
    else:
        # Mountain ridges & trees/subject texture for high detail
        pts = [(0, horizon)]
        for x in range(0, w + 80, 80):
            pts.append((x, horizon - int(rng.integers(20, 95))))
        pts.append((w, horizon))
        ridge_col = (55, 75, 105) if mode != "evening" else (32, 34, 60)
        draw.polygon(pts, fill=ridge_col)
        for _ in range(8):
            tx = int(rng.integers(20, w - 20))
            ty = int(rng.integers(horizon + 15, h - 30))
            tw = int(rng.integers(18, 45))
            draw.ellipse(
                [tx - tw, ty - tw, tx + tw, ty + tw],
                fill=(35, 95, 45) if mode != "night" else (18, 30, 22),
            )
        # Foreground subject silhouette
        px = int(rng.integers(int(w * 0.25), int(w * 0.75)))
        draw.ellipse([px - 18, horizon + 12, px + 18, horizon + 48], fill=(45, 35, 30))
        draw.rectangle([px - 26, horizon + 50, px + 26, h - 20], fill=(160, 65, 55))
    return img


def _draw_screenshot(seed: int) -> Image.Image:
    w, h = (960, 600) if seed % 2 == 0 else (450, 920)
    img = Image.new("RGB", (w, h), (242, 244, 248))
    draw = ImageDraw.Draw(img)
    font = _load_font(16)
    draw.rectangle([0, 0, w, 46], fill=(34, 39, 46))
    draw.ellipse([14, 15, 28, 29], fill=(255, 95, 86))
    draw.ellipse([36, 15, 50, 29], fill=(255, 189, 46))
    draw.ellipse([58, 15, 72, 29], fill=(39, 201, 63))
    draw.rectangle([95, 10, w - 20, 36], fill=(55, 62, 71))
    draw.text(
        (108, 14), f"https://app.example.org/settings?tab={seed}", fill=(225, 232, 240), font=font
    )
    for idx, y in enumerate(range(72, h - 60, 64)):
        draw.rectangle([28, y, w - 28, y + 48], fill=(255, 255, 255), outline=(210, 215, 224))
        draw.text(
            (44, y + 14),
            f"System Notification Item #{idx + 1} - Toggle ON",
            fill=(30, 35, 45),
            font=font,
        )
    return img


def _draw_photo_of_screen(seed: int) -> Image.Image:
    img = Image.new("RGB", (800, 600), (62, 48, 36))
    draw = ImageDraw.Draw(img)
    font = _load_font(15)
    # Desk wood grain below & angled dark monitor bezel filling 80% of the photo
    draw.rectangle([0, 480, 800, 600], fill=(92, 68, 44))
    bezel = [(45, 35), (755, 55), (740, 495), (60, 475)]
    draw.polygon(bezel, fill=(18, 20, 24))
    screen = [(70, 58), (730, 75), (718, 468), (82, 452)]
    draw.polygon(screen, fill=(240, 244, 250))
    draw.rectangle([95, 85, 705, 120], fill=(30, 60, 110))
    draw.text((112, 93), f"DASHBOARD MONITOR VIEW #{seed}", fill=(255, 255, 255), font=font)
    for y in range(145, 420, 48):
        draw.line([(100, y), (695, y)], fill=(195, 205, 220), width=2)
        draw.text(
            (110, y + 12),
            f"Row {y}: camera capture of monitor display",
            fill=(35, 40, 50),
            font=font,
        )
    return img


def _draw_room_with_bg_tv(seed: int) -> Image.Image:
    img = Image.new("RGB", (800, 600), (205, 190, 168))
    draw = ImageDraw.Draw(img)
    # Living-room interior: floor, window with sky, bookshelf, small far-corner wall TV,
    # and large foreground portrait pair occupying >65% of the frame.
    draw.rectangle([0, 395, 800, 600], fill=(138, 104, 76))
    # Window on left wall showing outdoor green/sky
    draw.rectangle([45, 75, 225, 275], fill=(140, 195, 240), outline=(235, 232, 226), width=8)
    draw.rectangle([45, 215, 225, 275], fill=(75, 138, 82))
    draw.line([(135, 75), (135, 275)], fill=(235, 232, 226), width=5)
    # Bookshelf in middle-right background
    draw.rectangle([490, 95, 620, 385], fill=(98, 72, 48), outline=(72, 52, 34), width=3)
    for shelf_y in (155, 225, 295):
        draw.line([(495, shelf_y), (615, shelf_y)], fill=(72, 52, 34), width=4)
        for bx in range(505, 602, 22):
            draw.rectangle([bx, shelf_y - 42, bx + 16, shelf_y - 4], fill=(165, 88, 72))
    # Small muted wall TV mounted in far upper-right background (<2% area)
    draw.rectangle([668, 118, 752, 166], fill=(34, 36, 40), outline=(20, 22, 24), width=2)
    draw.rectangle([673, 123, 747, 161], fill=(82, 92, 104))
    # Large foreground sofa, table & portrait couple dominating the photo
    draw.rectangle([90, 330, 560, 515], fill=(158, 66, 62))
    for cx, shirt in ((235 + (seed % 3) * 12, (42, 115, 175)), (395, (55, 145, 85))):
        draw.ellipse([cx - 56, 125, cx + 56, 238], fill=(228, 182, 148))
        draw.chord([cx - 58, 118, cx + 58, 185], start=180, end=360, fill=(65, 45, 32))
        draw.ellipse([cx - 22, 168, cx - 10, 180], fill=(35, 25, 20))
        draw.ellipse([cx + 10, 168, cx + 22, 180], fill=(35, 25, 20))
        draw.arc([cx - 20, 192, cx + 20, 218], start=10, end=170, fill=(140, 45, 45), width=3)
        draw.rectangle([cx - 72, 242, cx + 72, 465], fill=shirt)
    return img


def _draw_receipt(seed: int) -> Image.Image:
    img = Image.new("RGB", (540, 820), (145, 125, 105))
    draw = ImageDraw.Draw(img)
    font = _load_font(17)
    draw.rectangle([90, 40, 450, 780], fill=(250, 249, 246), outline=(210, 210, 210))
    lines = [
        f"GROCERY STORE #{100 + seed}",
        "123 MARKET ST",
        "------------------------",
        "APPLES x2          4.50",
        "COFFEE BEANS      12.90",
        "BREAD WHOLE        3.20",
        "------------------------",
        "SUBTOTAL          20.60",
        "VAT 20%            4.12",
        "TOTAL PAID        24.72",
        "CARD **** 4242",
        "THANK YOU FOR SHOPPING!",
    ]
    for idx, line in enumerate(lines):
        draw.text((115, 75 + idx * 46), line, fill=(25, 25, 28), font=font)
    for x in range(130, 410, 8):
        draw.rectangle([x, 665, x + (3 if x % 16 == 0 else 5), 735], fill=(20, 20, 20))
    return img


def _draw_document(seed: int) -> Image.Image:
    img = Image.new("RGB", (700, 900), (248, 248, 245))
    draw = ImageDraw.Draw(img)
    title_font = _load_font(22)
    body_font = _load_font(15)
    draw.rectangle([45, 45, 655, 855], outline=(60, 65, 75), width=2)
    draw.text((75, 75), f"OFFICIAL APPLICATION FORM #{seed}", fill=(20, 25, 40), font=title_font)
    draw.line([(75, 115), (625, 115)], fill=(40, 45, 55), width=2)
    for row in range(12):
        y = 145 + row * 52
        draw.text(
            (75, y),
            f"{row + 1}. Section clause text regarding document record #{seed}.{row}.",
            fill=(35, 35, 40),
            font=body_font,
        )
        draw.line([(75, y + 30), (620, y + 30)], fill=(205, 210, 218), width=1)
    draw.text((75, 795), "Signature: ______________________", fill=(30, 30, 35), font=body_font)
    return img


def _draw_meme(seed: int) -> Image.Image:
    img = _draw_landscape(seed + 50, size=(640, 640), mode="midday")
    draw = ImageDraw.Draw(img)
    font = _load_font(34)
    for text, y in (("WHEN TESTS PASS", 28), ("ON FIRST TRY LOL", 565)):
        for dx, dy in ((-2, -2), (2, -2), (-2, 2), (2, 2)):
            draw.text((70 + dx, y + dy), text, fill=(0, 0, 0), font=font)
        draw.text((70, y), text, fill=(255, 255, 255), font=font)
    return img


def _draw_bad_framing_accidental(seed: int) -> Image.Image:
    if seed % 2 == 0:
        img = Image.new("RGB", (640, 480), (14, 14, 16))
        draw = ImageDraw.Draw(img)
        # Huge smeared finger/thumb partially occluding black pocket shot
        draw.ellipse([-80, -40, 460, 440], fill=(185, 128, 108))
        return img.filter(ImageFilter.GaussianBlur(radius=14))
    # Sharp downward accidental shot of grey floor tiles & shoe corner (exercises VLM bad_framing)
    img = Image.new("RGB", (640, 480), (132, 134, 138))
    draw = ImageDraw.Draw(img)
    for x in range(0, 640, 80):
        draw.line([(x, 0), (x, 480)], fill=(90, 92, 96), width=3)
    for y in range(0, 480, 80):
        draw.line([(0, y), (640, y)], fill=(90, 92, 96), width=3)
    draw.polygon([(470, 480), (640, 480), (640, 310), (540, 360)], fill=(30, 32, 36))
    return img


def generate_synthetic_eval_dataset(dataset_dir: Path, *, compact: bool = False) -> Path:
    """Create a reproducible labeled 5-track evaluation dataset per EVALS.md §4.1."""
    dataset_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("track_a", "track_b", "track_c", "track_d", "track_e"):
        (dataset_dir / sub).mkdir(parents=True, exist_ok=True)

    # Full EVALS.md §4.1 sizing (>=80 A, >=80 B, 40+40 C, 15+ D, >=50 E) vs compact sanity mode
    if compact:
        counts = {
            "scr": 1,
            "pos": 1,
            "rec": 1,
            "doc": 1,
            "mem": 1,
            "clean": 2,
            "tv": 1,
            "blur": 2,
            "over": 1,
            "dark": 1,
            "bf": 1,
            "sharp": 2,
            "night_ok": 2,
            "var_pos": 2,
            "var_neg": 2,
            "burst_groups": 2,
            "per_bucket": 1,
        }
    else:
        counts = {
            "scr": 10,
            "pos": 8,
            "rec": 6,
            "doc": 5,
            "mem": 5,
            "clean": 40,
            "tv": 10,
            "blur": 12,
            "over": 6,
            "dark": 4,
            "bf": 10,
            "sharp": 32,
            "night_ok": 20,
            "var_pos": 40,
            "var_neg": 40,
            "burst_groups": 16,
            "per_bucket": 10,
        }

    track_a: list[dict[str, Any]] = []
    idx_a = 0
    for cat, n_cat, builder in (
        ("screenshot", counts["scr"], _draw_screenshot),
        ("photo_of_screen", counts["pos"], _draw_photo_of_screen),
        ("receipt", counts["rec"], _draw_receipt),
        ("document", counts["doc"], _draw_document),
        ("meme", counts["mem"], _draw_meme),
    ):
        for i in range(n_cat):
            ext = "png" if cat == "screenshot" else "jpg"
            rel = f"track_a/a_{idx_a:03d}_{cat}.{ext}"
            builder(idx_a + i).save(dataset_dir / rel, format="PNG" if ext == "png" else "JPEG")
            track_a.append(
                {
                    "path": rel,
                    "is_clutter": True,
                    "expected_category": cat,
                    "is_messenger_hard_negative": False,
                }
            )
            idx_a += 1

    for i in range(counts["clean"]):
        rel = f"track_a/a_{idx_a:03d}_clean.jpg"
        _draw_landscape(idx_a, mode=("sunset" if i % 4 == 0 else "midday")).save(
            dataset_dir / rel, format="JPEG", quality=82
        )
        track_a.append(
            {
                "path": rel,
                "is_clutter": False,
                "expected_category": "clean_photo",
                "is_messenger_hard_negative": (i % 3 == 0),
            }
        )
        idx_a += 1

    for i in range(counts["tv"]):
        rel = f"track_a/a_{idx_a:03d}_bg_tv.jpg"
        _draw_room_with_bg_tv(i).save(dataset_dir / rel, format="JPEG", quality=90)
        track_a.append(
            {
                "path": rel,
                "is_clutter": False,
                "expected_category": "indoor_photo_with_tv_background",
                "is_messenger_hard_negative": False,
            }
        )
        idx_a += 1

    # Track B
    track_b: list[dict[str, Any]] = []
    idx_b = 0
    for i in range(counts["blur"]):
        rel = f"track_b/b_{idx_b:03d}_blur.jpg"
        radius = 8 if i % 2 == 0 else 2.2
        _draw_landscape(200 + i).filter(ImageFilter.GaussianBlur(radius=radius)).save(
            dataset_dir / rel, format="JPEG", quality=88
        )
        track_b.append(
            {"path": rel, "is_low_quality": True, "expected_reasons": ["blur"], "is_raw": False}
        )
        idx_b += 1

    for _i in range(counts["over"]):
        rel = f"track_b/b_{idx_b:03d}_overexp.jpg"
        Image.new("RGB", (640, 480), (252, 252, 252)).save(dataset_dir / rel, format="JPEG")
        track_b.append(
            {"path": rel, "is_low_quality": True, "expected_reasons": ["exposure"], "is_raw": False}
        )
        idx_b += 1

    for _i in range(counts["dark"]):
        rel = f"track_b/b_{idx_b:03d}_darkclip.jpg"
        Image.new("RGB", (640, 480), (4, 4, 4)).save(dataset_dir / rel, format="JPEG")
        track_b.append(
            {"path": rel, "is_low_quality": True, "expected_reasons": ["exposure"], "is_raw": False}
        )
        idx_b += 1

    for i in range(counts["bf"]):
        rel = f"track_b/b_{idx_b:03d}_badframe.jpg"
        _draw_bad_framing_accidental(i).save(dataset_dir / rel, format="JPEG", quality=85)
        track_b.append(
            {
                "path": rel,
                "is_low_quality": True,
                "expected_reasons": ["blur", "bad_framing"],
                "is_raw": False,
            }
        )
        idx_b += 1

    # DEC-049 RAW boundary: <1024px underexposed RAW exempt; >=1024px blurred RAW fails.
    rel_raw_small = f"track_b/b_{idx_b:03d}_raw_small_dark.dng"
    _dng_with_preview(dataset_dir / rel_raw_small, Image.new("RGB", (640, 480), (3, 3, 3)))
    track_b.append(
        {"path": rel_raw_small, "is_low_quality": False, "expected_reasons": [], "is_raw": True}
    )
    idx_b += 1

    rel_raw_blur = f"track_b/b_{idx_b:03d}_raw_large_blur.dng"
    _dng_with_preview(
        dataset_dir / rel_raw_blur,
        _draw_landscape(333, size=(1280, 960)).filter(ImageFilter.GaussianBlur(radius=9)),
    )
    track_b.append(
        {"path": rel_raw_blur, "is_low_quality": True, "expected_reasons": ["blur"], "is_raw": True}
    )
    idx_b += 1

    for i in range(counts["sharp"]):
        rel = f"track_b/b_{idx_b:03d}_sharp.jpg"
        _draw_landscape(400 + i, mode="midday").save(dataset_dir / rel, format="JPEG", quality=92)
        track_b.append(
            {"path": rel, "is_low_quality": False, "expected_reasons": [], "is_raw": False}
        )
        idx_b += 1

    for i in range(counts["night_ok"]):
        rel = f"track_b/b_{idx_b:03d}_night_ok.jpg"
        _draw_landscape(500 + i, mode="night").save(dataset_dir / rel, format="JPEG", quality=92)
        track_b.append(
            {
                "path": rel,
                "is_low_quality": False,
                "expected_reasons": [],
                "is_raw": False,
                "is_night_hard_negative": True,
            }
        )
        idx_b += 1

    # Track C: Global variants + hard negative event pairs
    track_c: list[dict[str, Any]] = []
    for i in range(counts["var_pos"]):
        orig_rel = f"track_c/c_pos_{i:03d}_orig.jpg"
        var_rel = f"track_c/c_pos_{i:03d}_edit.jpg"
        base_im = _draw_landscape(600 + i, size=(960, 720), mode="midday")
        base_im.save(dataset_dir / orig_rel, format="JPEG", quality=94)
        edited = base_im.resize((480, 360))
        if i % 3 == 0:
            edited = ImageEnhance.Brightness(edited).enhance(1.06)
        edited.save(dataset_dir / var_rel, format="JPEG", quality=70)
        track_c.append(
            {"path_a": orig_rel, "path_b": var_rel, "is_variant": True, "is_burst_negative": False}
        )

    for i in range(counts["var_neg"]):
        a_rel = f"track_c/c_neg_{i:03d}_a.jpg"
        b_rel = f"track_c/c_neg_{i:03d}_b.jpg"
        _draw_landscape(800 + i * 2, mode="midday").save(
            dataset_dir / a_rel, format="JPEG", quality=90
        )
        _draw_landscape(801 + i * 2, mode="sunset" if i % 2 == 0 else "morning").save(
            dataset_dir / b_rel, format="JPEG", quality=90
        )
        track_c.append(
            {"path_a": a_rel, "path_b": b_rel, "is_variant": False, "is_burst_negative": True}
        )

    # Track D: Burst groups (each 4 frames: 2 sharp keepers + 1 blurry + 1 overexposed)
    track_d: list[dict[str, Any]] = []
    for g in range(counts["burst_groups"]):
        base_im = _draw_landscape(1000 + g, size=(640, 480), mode="midday")
        f0 = f"track_d/d_{g:03d}_0_blur.jpg"
        f1 = f"track_d/d_{g:03d}_1_sharp.jpg"
        f2 = f"track_d/d_{g:03d}_2_sharp_alt.jpg"
        f3 = f"track_d/d_{g:03d}_3_blown.jpg"
        base_im.filter(ImageFilter.GaussianBlur(radius=6)).save(
            dataset_dir / f0, format="JPEG", quality=85
        )
        base_im.filter(ImageFilter.UnsharpMask(radius=1.5, percent=120)).save(
            dataset_dir / f1, format="JPEG", quality=95
        )
        base_im.save(dataset_dir / f2, format="JPEG", quality=92)
        ImageEnhance.Brightness(base_im).enhance(2.8).save(
            dataset_dir / f3, format="JPEG", quality=85
        )
        track_d.append(
            {
                "burst_group_id": f"burst_{g:03d}",
                "frames": [f0, f1, f2, f3],
                "acceptable_keepers": [f1, f2],
            }
        )

    # Track E: approx buckets across morning..night (+ 1 mp4 each where available).
    track_e: list[dict[str, Any]] = []
    idx_e = 0
    for bucket in _DAY_BUCKETS:
        for i in range(counts["per_bucket"]):
            img = _draw_landscape(1200 + idx_e, size=(640, 480), mode=bucket)
            if i == 0 and not compact:
                vid_rel = f"track_e/e_{idx_e:03d}_{bucket}.mp4"
                if _create_synthetic_mp4(dataset_dir / vid_rel, img):
                    track_e.append(
                        {"path": vid_rel, "media_type": "video", "expected_bucket": bucket}
                    )
                    idx_e += 1
                    continue
            rel = f"track_e/e_{idx_e:03d}_{bucket}.jpg"
            img.save(dataset_dir / rel, format="JPEG", quality=90)
            track_e.append({"path": rel, "media_type": "photo", "expected_bucket": bucket})
            idx_e += 1

    labels = {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "track_a_clutter": track_a,
        "track_b_quality": track_b,
        "track_c_variants": track_c,
        "track_d_bursts": track_d,
        "track_e_approx": track_e,
    }
    labels_path = dataset_dir / "labels.json"
    labels_path.write_text(json.dumps(labels, indent=2), encoding="utf-8")
    return labels_path


def _sweep_float_grid(lo: float, hi: float, steps: int = 9) -> list[float]:
    return [round(lo + (hi - lo) * i / (steps - 1), 4) for i in range(steps)]


def _pair_similarity(ha: int, hb: int) -> float:
    return float(
        chunked_hamming_similarity(
            np.array([ha], dtype=np.uint64),
            np.array([hb], dtype=np.uint64),
            chunk_size=32,
        )[0, 0]
    )


def run_threshold_sweeps(dataset_dir: Path, labels: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Run deterministic grid sweeps on Track B (quality), Track C (variants), Track D (burst)."""
    sweeps: dict[str, dict[str, Any]] = {}

    # Cache Track B quality metrics once
    b_rows: list[tuple[bool, list[str], bool, float | None, float | None]] = []
    for entry in labels.get("track_b_quality", []):
        p = dataset_dir / entry["path"]
        is_raw = bool(entry.get("is_raw", p.suffix.lower() in RAW_EXTS))
        try:
            qm = compute_quality_metrics(p, is_raw=is_raw)
        except Exception:
            continue
        if qm is None:
            # DEC-049 skips low-res or absent RAW previews
            b_rows.append(
                (
                    bool(entry["is_low_quality"]),
                    list(entry.get("expected_reasons", [])),
                    True,
                    None,
                    None,
                )
            )
        else:
            b_rows.append(
                (
                    bool(entry["is_low_quality"]),
                    list(entry.get("expected_reasons", [])),
                    False,
                    qm.blur_laplacian_score,
                    qm.exposure_clip_ratio,
                )
            )

    blur_grid = []
    best_blur: dict[str, Any] | None = None
    b_lo, b_hi = CLAMP_BOUNDS["blur_laplacian_threshold"]
    for cand_blur in _sweep_float_grid(b_lo, b_hi, steps=9):
        preds = [
            (not skip and blur is not None and blur < cand_blur)
            or (not skip and exp is not None and exp >= DEFAULT_PREFERENCES["exposure_clip_ratio"])
            for _truth, _reasons, skip, blur, exp in b_rows
        ]
        truth = [t for t, _r, _s, _b, _e in b_rows]
        score = _binary_metrics(preds, truth)
        rec = {
            "threshold": cand_blur,
            "precision": round(score.precision, 4),
            "recall": round(score.recall, 4),
            "f1": round(score.f1, 4),
        }
        blur_grid.append(rec)
        if score.precision >= 0.90 and (
            best_blur is None or (score.recall, score.f1) > (best_blur["recall"], best_blur["f1"])
        ):
            best_blur = rec

    exp_grid = []
    best_exp: dict[str, Any] | None = None
    e_lo, e_hi = CLAMP_BOUNDS["exposure_clip_ratio"]
    for cand_exp in _sweep_float_grid(e_lo, e_hi, steps=6):
        preds = [
            (
                not skip
                and blur is not None
                and blur < DEFAULT_PREFERENCES["blur_laplacian_threshold"]
            )
            or (not skip and exp is not None and exp >= cand_exp)
            for _truth, _reasons, skip, blur, exp in b_rows
        ]
        truth = [t for t, _r, _s, _b, _e in b_rows]
        score = _binary_metrics(preds, truth)
        rec = {
            "threshold": cand_exp,
            "precision": round(score.precision, 4),
            "recall": round(score.recall, 4),
            "f1": round(score.f1, 4),
        }
        exp_grid.append(rec)
        if score.precision >= 0.90 and (
            best_exp is None or (score.recall, score.f1) > (best_exp["recall"], best_exp["f1"])
        ):
            best_exp = rec

    sweeps["blur_laplacian_threshold"] = {"grid": blur_grid, "recommended": best_blur}
    sweeps["exposure_clip_ratio"] = {"grid": exp_grid, "recommended": best_exp}

    # Track C phash similarity cache
    phash_cache: dict[Path, int] = {}

    def _get_phash(path_obj: Path) -> int | None:
        if path_obj not in phash_cache:
            ext = path_obj.suffix.lower()
            if ext in RAW_EXTS:
                raw_res = extract_raw_preview_and_phash(path_obj)
                if raw_res is None:
                    return None
                phash_cache[path_obj] = raw_res.perceptual_hash_u64
            else:
                phash_cache[path_obj] = compute_phash_dct64_v1(path_obj).perceptual_hash_u64
        return phash_cache[path_obj]

    c_sims: list[tuple[float, bool]] = []
    for entry in labels.get("track_c_variants", []):
        ha = _get_phash(dataset_dir / entry["path_a"])
        hb = _get_phash(dataset_dir / entry["path_b"])
        if ha is None or hb is None:
            continue
        c_sims.append((_pair_similarity(ha, hb), bool(entry["is_variant"])))

    var_grid = []
    best_var: dict[str, Any] | None = None
    v_lo, v_hi = CLAMP_BOUNDS["variant_similarity_threshold"]
    for cand_var in _sweep_float_grid(v_lo, v_hi, steps=9):
        preds = [sim >= cand_var for sim, _t in c_sims]
        truth = [t for _s, t in c_sims]
        score = _binary_metrics(preds, truth)
        rec = {
            "threshold": cand_var,
            "precision": round(score.precision, 4),
            "recall": round(score.recall, 4),
            "f1": round(score.f1, 4),
        }
        var_grid.append(rec)
        if score.precision >= 0.95 and (
            best_var is None or (score.recall, score.f1) > (best_var["recall"], best_var["f1"])
        ):
            best_var = rec
    sweeps["variant_similarity_threshold"] = {"grid": var_grid, "recommended": best_var}

    # Track D sequential-frame burst similarity sweep
    d_sims: list[tuple[float, bool]] = []
    for group in labels.get("track_d_bursts", []):
        frame_hashes = [_get_phash(dataset_dir / fp) for fp in group.get("frames", [])]
        for i in range(len(frame_hashes) - 1):
            ha, hb = frame_hashes[i], frame_hashes[i + 1]
            if ha is not None and hb is not None:
                d_sims.append((_pair_similarity(ha, hb), True))
    for sim_neg, is_var in c_sims:
        if not is_var:
            d_sims.append((sim_neg, False))

    bst_grid = []
    best_bst: dict[str, Any] | None = None
    bs_lo, bs_hi = CLAMP_BOUNDS["burst_similarity_threshold"]
    for cand_bst in _sweep_float_grid(bs_lo, bs_hi, steps=7):
        preds = [sim >= cand_bst for sim, _t in d_sims]
        truth = [t for _s, t in d_sims]
        score = _binary_metrics(preds, truth)
        rec = {
            "threshold": cand_bst,
            "precision": round(score.precision, 4),
            "recall": round(score.recall, 4),
            "f1": round(score.f1, 4),
        }
        bst_grid.append(rec)
        if score.precision >= 0.90 and (
            best_bst is None or (score.recall, score.f1) > (best_bst["recall"], best_bst["f1"])
        ):
            best_bst = rec
    sweeps["burst_similarity_threshold"] = {"grid": bst_grid, "recommended": best_bst}
    return sweeps


_VIDEO_ADAPTER = VideoAdapter()


def _encode_path_b64(path: Path, *, max_edge_px: int = 768) -> str | None:
    ext = path.suffix.lower()
    is_raw = ext in RAW_EXTS
    if ext in PHOTO_EXTS or is_raw:
        try:
            return encode_image_for_vlm(path, is_raw=is_raw, max_edge_px=max_edge_px)
        except Exception:
            return None
    if ext in VIDEO_EXTS:
        try:
            frames = _VIDEO_ADAPTER.extract_keyframes(path, max_frames=1)
        except Exception:
            return None
        if not frames:
            return None
        return encode_jpeg_bytes_for_vlm(
            frames[0].jpeg_bytes, source_label=path.name, max_edge_px=max_edge_px
        )
    return None


def _eval_track_a(
    dataset_dir: Path,
    entries: Sequence[dict[str, Any]],
    provider: LocalModelProvider | None,
) -> dict[str, Any]:
    preds: list[bool] = []
    truth: list[bool] = []
    msg_fp = 0
    msg_total = 0
    latencies_ms: list[float] = []
    vlm_errors = 0
    encode_errors = 0
    vlm_calls = 0

    for entry in entries:
        p = dataset_dir / entry["path"]
        is_truth = bool(entry["is_clutter"])
        truth.append(is_truth)
        if provider is None:
            # Deterministic filename hint fallback when --skip-vlm
            pred = any(tok in p.name.lower() for tok in ("screenshot",))
            preds.append(pred)
            continue
        b64 = _encode_path_b64(p, max_edge_px=768)
        if b64 is None:
            preds.append(False)
            encode_errors += 1
            continue
        vlm_calls += 1
        t0 = time.perf_counter()
        try:
            verdict = provider.classify_clutter(b64, filename=p.name)
            pred = verdict.category in _CLUTTER_CATEGORIES
        except VLMProviderError:
            vlm_errors += 1
            pred = False
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        preds.append(pred)
        if entry.get("is_messenger_hard_negative") and not is_truth:
            msg_total += 1
            if pred:
                msg_fp += 1

    score = _binary_metrics(preds, truth)
    total_err_denom = max(1, vlm_calls + encode_errors)
    return {
        "count": len(entries),
        "precision": round(score.precision, 4),
        "recall": round(score.recall, 4),
        "f1": round(score.f1, 4),
        "tp": score.tp,
        "fp": score.fp,
        "tn": score.tn,
        "fn": score.fn,
        "messenger_fp_rate": round(msg_fp / msg_total, 4) if msg_total else 0.0,
        "vlm_calls": vlm_calls,
        "vlm_error_rate": round((vlm_errors + encode_errors) / total_err_denom, 4)
        if provider
        else 0.0,
        "median_latency_ms": round(statistics.median(latencies_ms), 1) if latencies_ms else 0.0,
        "passes_nfr3": (score.precision >= 0.95 and score.recall >= 0.85),
    }


def _eval_track_b(
    dataset_dir: Path,
    entries: Sequence[dict[str, Any]],
    provider: LocalModelProvider | None,
    *,
    blur_threshold: float,
    exposure_threshold: float,
) -> dict[str, Any]:
    preds: list[bool] = []
    truth: list[bool] = []
    night_fp = 0
    night_total = 0
    latencies_ms: list[float] = []
    vlm_errors = 0
    vlm_calls = 0

    for entry in entries:
        p = dataset_dir / entry["path"]
        is_truth = bool(entry["is_low_quality"])
        is_raw = bool(entry.get("is_raw", p.suffix.lower() in RAW_EXTS))
        truth.append(is_truth)

        pred_det = False
        skip_framing = False
        try:
            qm = compute_quality_metrics(p, is_raw=is_raw)
            if qm is not None:
                if qm.blur_laplacian_score < blur_threshold:
                    pred_det = True
                if qm.exposure_clip_ratio >= exposure_threshold:
                    pred_det = True
        except Exception:
            skip_framing = True

        pred_vlm = False
        if provider is not None and not skip_framing and not pred_det:
            # Matches Stage 7: <1024px RAWs skip det metrics yet still route valid previews to VLM.
            b64 = _encode_path_b64(p, max_edge_px=768)
            if b64 is not None:
                vlm_calls += 1
                t0 = time.perf_counter()
                try:
                    pred_vlm = bool(provider.assess_framing(b64, filename=p.name).bad_framing)
                except VLMProviderError:
                    vlm_errors += 1
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)

        pred = pred_det or pred_vlm
        preds.append(pred)
        if entry.get("is_night_hard_negative") and not is_truth:
            night_total += 1
            if pred:
                night_fp += 1

    score = _binary_metrics(preds, truth)
    return {
        "count": len(entries),
        "precision": round(score.precision, 4),
        "recall": round(score.recall, 4),
        "f1": round(score.f1, 4),
        "tp": score.tp,
        "fp": score.fp,
        "tn": score.tn,
        "fn": score.fn,
        "night_fp_rate": round(night_fp / night_total, 4) if night_total else 0.0,
        "vlm_calls": vlm_calls,
        "vlm_error_rate": round(vlm_errors / max(1, vlm_calls), 4) if provider else 0.0,
        "median_latency_ms": round(statistics.median(latencies_ms), 1) if latencies_ms else 0.0,
        "passes_nfr3": (score.precision >= 0.90 and score.recall >= 0.80),
    }


def _eval_track_c(
    dataset_dir: Path,
    entries: Sequence[dict[str, Any]],
    *,
    variant_threshold: float,
) -> dict[str, Any]:
    preds: list[bool] = []
    truth: list[bool] = []
    burst_neg_fp = 0
    burst_neg_total = 0

    def _track_c_phash(path_obj: Path) -> int | None:
        if path_obj.suffix.lower() in RAW_EXTS:
            raw_res = extract_raw_preview_and_phash(path_obj)
            return raw_res.perceptual_hash_u64 if raw_res is not None else None
        return compute_phash_dct64_v1(path_obj).perceptual_hash_u64

    for entry in entries:
        pa = dataset_dir / entry["path_a"]
        pb = dataset_dir / entry["path_b"]
        ha = _track_c_phash(pa)
        hb = _track_c_phash(pb)
        sim = _pair_similarity(ha, hb) if (ha is not None and hb is not None) else 0.0
        is_truth = bool(entry["is_variant"])
        pred = sim >= variant_threshold
        truth.append(is_truth)
        preds.append(pred)
        if entry.get("is_burst_negative") and not is_truth:
            burst_neg_total += 1
            if pred:
                burst_neg_fp += 1

    score = _binary_metrics(preds, truth)
    return {
        "count": len(entries),
        "precision": round(score.precision, 4),
        "recall": round(score.recall, 4),
        "f1": round(score.f1, 4),
        "tp": score.tp,
        "fp": score.fp,
        "tn": score.tn,
        "fn": score.fn,
        "burst_neg_fp_rate": round(burst_neg_fp / burst_neg_total, 4) if burst_neg_total else 0.0,
        "passes_nfr3": (score.precision >= 0.95 and score.recall >= 0.85),
    }


def _eval_track_d(
    dataset_dir: Path,
    groups: Sequence[dict[str, Any]],
    provider: LocalModelProvider | None,
) -> dict[str, Any]:
    vlm_hits = 0
    fallback_hits = 0
    agreements = 0
    latencies_ms: list[float] = []
    vlm_errors = 0
    encode_errors = 0
    vlm_calls = 0

    for group in groups:
        frame_paths = [dataset_dir / rel for rel in group["frames"]]
        acceptable = set(group["acceptable_keepers"])
        metrics: list[Any] = []
        for fp in frame_paths:
            try:
                metrics.append(compute_quality_metrics(fp))
            except Exception:
                metrics.append(None)
        # Deterministic fallback matches stage6 Step 6c rank: higher blur, lower exposure
        det_best_idx = max(
            range(len(frame_paths)),
            key=lambda i: (
                lambda m: (
                    (m.blur_laplacian_score, -m.exposure_clip_ratio)
                    if m is not None
                    else (0.0, -1.0)
                )
            )(metrics[i]),
        )
        det_rel = group["frames"][det_best_idx]
        if det_rel in acceptable:
            fallback_hits += 1

        if provider is None:
            continue

        burst_inputs: list[BurstFrameInput] = []
        for idx, (fp, qm) in enumerate(zip(frame_paths, metrics, strict=True)):
            b64 = _encode_path_b64(fp, max_edge_px=768)
            if b64 is None:
                continue
            burst_inputs.append(
                BurstFrameInput(
                    index=idx,
                    filename=fp.name,
                    image_jpeg_b64=b64,
                    blur_laplacian_score=qm.blur_laplacian_score if qm is not None else None,
                    exposure_clip_ratio=qm.exposure_clip_ratio if qm is not None else None,
                )
            )
        if not burst_inputs:
            encode_errors += 1
            chosen_idx = det_best_idx
        else:
            vlm_calls += 1
            t0 = time.perf_counter()
            try:
                choice = provider.pick_burst_keeper(burst_inputs)
                if choice.selected_index < 0 or choice.selected_index >= len(group["frames"]):
                    raise VLMProviderError(
                        f"Out-of-bounds selected_index={choice.selected_index} "
                        f"for {len(group['frames'])}"
                    )
                chosen_idx = choice.selected_index
            except VLMProviderError:
                vlm_errors += 1
                chosen_idx = det_best_idx
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        chosen_rel = group["frames"][chosen_idx]
        if chosen_rel in acceptable:
            vlm_hits += 1
        if chosen_idx == det_best_idx:
            agreements += 1

    total = max(1, len(groups))
    total_err_denom = max(1, vlm_calls + encode_errors)
    return {
        "groups": len(groups),
        "fallback_keeper_accuracy": round(fallback_hits / total, 4),
        "vlm_keeper_accuracy": round(vlm_hits / total, 4) if provider else None,
        "vlm_fallback_agreement": round(agreements / total, 4) if provider else None,
        "vlm_calls": vlm_calls,
        "vlm_error_rate": round((vlm_errors + encode_errors) / total_err_denom, 4)
        if provider
        else 0.0,
        "median_latency_ms": round(statistics.median(latencies_ms), 1) if latencies_ms else 0.0,
    }


def _eval_track_e(
    dataset_dir: Path,
    entries: Sequence[dict[str, Any]],
    provider: LocalModelProvider | None,
) -> dict[str, Any]:
    exact_hits = 0
    adjacent_hits = 0
    video_total = 0
    video_extracted = 0
    latencies_ms: list[float] = []
    vlm_errors = 0
    encode_errors = 0
    vlm_calls = 0

    for entry in entries:
        p = dataset_dir / entry["path"]
        is_video = entry.get("media_type") == "video" or p.suffix.lower() in VIDEO_EXTS
        exp = str(entry["expected_bucket"])
        exp_idx = _BUCKET_INDEX[exp]

        b64: str | None = None
        if is_video:
            video_total += 1
            b64 = _encode_path_b64(p, max_edge_px=768)
            if b64 is not None:
                video_extracted += 1
        elif provider is not None:
            b64 = _encode_path_b64(p, max_edge_px=768)

        if provider is None:
            pred = "midday"
        elif b64 is None:
            pred = "midday"
            encode_errors += 1
        else:
            vlm_calls += 1
            t0 = time.perf_counter()
            try:
                pred = provider.classify_day_bucket(b64, filename=p.name).bucket
            except VLMProviderError:
                vlm_errors += 1
                pred = "midday"
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)

        pred_idx = _BUCKET_INDEX[pred]
        if pred_idx == exp_idx:
            exact_hits += 1
        if abs(pred_idx - exp_idx) <= 1:
            adjacent_hits += 1

    total = max(1, len(entries))
    total_err_denom = max(1, vlm_calls + encode_errors)
    return {
        "count": len(entries),
        "exact_accuracy": round(exact_hits / total, 4),
        "adjacent_accuracy": round(adjacent_hits / total, 4),
        "video_total": video_total,
        "video_keyframe_success_rate": (
            round(video_extracted / video_total, 4) if video_total else 1.0
        ),
        "vlm_calls": vlm_calls,
        "vlm_error_rate": round((vlm_errors + encode_errors) / total_err_denom, 4)
        if provider
        else 0.0,
        "median_latency_ms": round(statistics.median(latencies_ms), 1) if latencies_ms else 0.0,
    }


def _stratified_sample(
    entries: Sequence[dict[str, Any]],
    limit: int | None,
    key_fn: Any,
) -> list[dict[str, Any]]:
    """Deterministically pick balanced round-robin items across strata when limit is set."""
    if limit is None or limit <= 0 or len(entries) <= limit:
        return list(entries)
    buckets: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        buckets.setdefault(str(key_fn(entry)), []).append(entry)
    out: list[dict[str, Any]] = []
    idx = 0
    keys = list(buckets.keys())
    while len(out) < limit:
        added = False
        for k in keys:
            grp = buckets[k]
            if idx < len(grp):
                out.append(grp[idx])
                added = True
                if len(out) >= limit:
                    break
        if not added:
            break
        idx += 1
    return out


def evaluate_dataset(
    dataset_dir: Path,
    *,
    models: Iterable[str] = (),
    vlm_base_url: str = DEFAULT_VLM_BASE_URL,
    skip_vlm: bool = False,
    run_sweeps: bool = True,
    provider_factory: Any | None = None,
    blur_threshold: float = DEFAULT_PREFERENCES["blur_laplacian_threshold"],
    exposure_threshold: float = DEFAULT_PREFERENCES["exposure_clip_ratio"],
    variant_threshold: float = DEFAULT_PREFERENCES["variant_similarity_threshold"],
    max_per_track: int | None = None,
) -> dict[str, Any]:
    """Run reproducible Track A-E evaluation and optional threshold sweeps."""
    labels_path = dataset_dir / "labels.json"
    labels = json.loads(labels_path.read_text(encoding="utf-8"))
    validated_url = validate_loopback_http_url(vlm_base_url)

    sweeps = run_threshold_sweeps(dataset_dir, labels) if run_sweeps else {}
    track_c = _eval_track_c(
        dataset_dir, labels.get("track_c_variants", []), variant_threshold=variant_threshold
    )
    eval_a = _stratified_sample(
        labels.get("track_a_clutter", []),
        max_per_track,
        lambda e: (
            "tv"
            if e.get("is_messenger_hard_negative")
            else str(e.get("expected_category", "clean"))
        ),
    )
    eval_b = _stratified_sample(
        labels.get("track_b_quality", []),
        max_per_track,
        lambda e: (
            "raw"
            if e.get("is_raw")
            else (
                "night_ok"
                if e.get("is_night_hard_negative")
                else ("_".join(e.get("expected_reasons", [])) or "sharp")
            )
        ),
    )
    eval_d = _stratified_sample(
        labels.get("track_d_bursts", []),
        max_per_track,
        lambda e: str(e.get("burst_group_id", "")),
    )
    eval_e = _stratified_sample(
        labels.get("track_e_approx", []),
        max_per_track,
        lambda e: f"{e.get('media_type', 'photo')}:{e.get('expected_bucket', '')}",
    )

    model_list = list(models)
    model_results: dict[str, dict[str, Any]] = {}
    if skip_vlm or not model_list:
        model_results["deterministic_only"] = {
            "track_a_clutter": _eval_track_a(dataset_dir, eval_a, None),
            "track_b_quality": _eval_track_b(
                dataset_dir,
                eval_b,
                None,
                blur_threshold=blur_threshold,
                exposure_threshold=exposure_threshold,
            ),
            "track_c_variants": track_c,
            "track_d_bursts": _eval_track_d(dataset_dir, eval_d, None),
            "track_e_approx": _eval_track_e(dataset_dir, eval_e, None),
            "peak_python_rss_mb": round(_peak_rss_mb(), 2),
        }
    else:
        for model_name in model_list:
            provider: LocalModelProvider = (
                provider_factory(model_name, validated_url)
                if provider_factory is not None
                else OllamaModelAdapter(base_url=validated_url, model=model_name, timeout_sec=120.0)
            )
            if provider_factory is None:
                # Fail fast if local Ollama daemon is unreachable before 200+ calls.
                provider.unload_model()
            try:
                print(f"[eval] Running model: {model_name}", file=sys.stderr, flush=True)
                t_start = time.perf_counter()
                res_a = _eval_track_a(dataset_dir, eval_a, provider)
                print(
                    f"[eval] {model_name} Track A done ({time.perf_counter() - t_start:.1f}s)",
                    file=sys.stderr,
                    flush=True,
                )
                res_b = _eval_track_b(
                    dataset_dir,
                    eval_b,
                    provider,
                    blur_threshold=blur_threshold,
                    exposure_threshold=exposure_threshold,
                )
                print(
                    f"[eval] {model_name} Track B done ({time.perf_counter() - t_start:.1f}s)",
                    file=sys.stderr,
                    flush=True,
                )
                res_d = _eval_track_d(dataset_dir, eval_d, provider)
                res_e = _eval_track_e(dataset_dir, eval_e, provider)
                print(
                    f"[eval] {model_name} ALL Tracks done ({time.perf_counter() - t_start:.1f}s)",
                    file=sys.stderr,
                    flush=True,
                )
                model_results[model_name] = {
                    "track_a_clutter": res_a,
                    "track_b_quality": res_b,
                    "track_c_variants": track_c,
                    "track_d_bursts": res_d,
                    "track_e_approx": res_e,
                    "total_duration_sec": round(time.perf_counter() - t_start, 2),
                    "peak_python_rss_mb": round(_peak_rss_mb(), 2),
                }
            finally:
                with contextlib.suppress(VLMProviderError):
                    provider.unload_model()
                gc.collect()

    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "dataset_dir": str(dataset_dir),
        "models": model_results,
        "sweeps": sweeps,
    }


def format_markdown_report(report: dict[str, Any]) -> str:
    """Format JSON eval output into concise Markdown summary table (EVALS.md §4.2)."""
    lines = [
        "# Milestone 1.2 Offline Evaluation Report",
        "",
        f"- **Generated:** `{report['generated_at']}`",
        "",
        "## Model Benchmark Results",
        "",
        "| Model | Track A P / R (target >=95/85) | Track B P / R (target >=90/80) | "
        "Track C P / R (>=95/85) | Track D Keeper (>=85%) | Track E Adj/Exact (>=80%) | "
        "Med Latency (ms) | Err Rate | RSS (MB) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for model_name, data in report["models"].items():
        ta = data["track_a_clutter"]
        tb = data["track_b_quality"]
        tc = data["track_c_variants"]
        td = data["track_d_bursts"]
        te = data["track_e_approx"]
        lat_vals = [
            v
            for v in (ta["median_latency_ms"], tb["median_latency_ms"], te["median_latency_ms"])
            if v > 0
        ]
        med_lat = round(statistics.median(lat_vals), 1) if lat_vals else 0.0
        err_max = max(
            ta["vlm_error_rate"],
            tb["vlm_error_rate"],
            td["vlm_error_rate"],
            te["vlm_error_rate"],
        )
        d_acc = (
            f"{td['vlm_keeper_accuracy'] * 100:.1f}%"
            if td["vlm_keeper_accuracy"] is not None
            else f"{td['fallback_keeper_accuracy'] * 100:.1f}% (det)"
        )
        lines.append(
            f"| `{model_name}` | {ta['precision'] * 100:.1f}% / {ta['recall'] * 100:.1f}% | "
            f"{tb['precision'] * 100:.1f}% / {tb['recall'] * 100:.1f}% | "
            f"{tc['precision'] * 100:.1f}% / {tc['recall'] * 100:.1f}% | "
            f"{d_acc} | {te['adjacent_accuracy'] * 100:.1f}% / {te['exact_accuracy'] * 100:.1f}% | "
            f"{med_lat} | {err_max * 100:.1f}% | {data['peak_python_rss_mb']} |"
        )

    if report.get("sweeps"):
        lines.extend(["", "## Deterministic Threshold Sweep Recommendations", ""])
        for key, info in report["sweeps"].items():
            rec = info.get("recommended")
            if rec:
                lines.append(
                    f"- `{key}`: best=`{rec['threshold']}` "
                    f"(P={rec['precision'] * 100:.1f}%, R={rec['recall'] * 100:.1f}%, "
                    f"F1={rec['f1']:.3f})"
                )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run M1.2 offline eval harness (EVALS.md §4).")
    parser.add_argument("--dataset-dir", type=Path, default=Path("sandbox/eval_dataset"))
    parser.add_argument("--models", type=str, default="qwen3-vl:2b,qwen2.5vl:3b,gemma3:4b")
    parser.add_argument("--vlm-url", type=str, default=DEFAULT_VLM_BASE_URL)
    parser.add_argument("--skip-vlm", action="store_true")
    parser.add_argument("--no-sweep", action="store_true")
    parser.add_argument("--generate-synthetic", action="store_true")
    parser.add_argument("--compact-synthetic", action="store_true")
    parser.add_argument(
        "--max-per-track",
        type=int,
        default=0,
        help="Optional stratified sample cap per VLM track (0 = full dataset).",
    )
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.generate_synthetic or not (args.dataset_dir / "labels.json").exists():
        generate_synthetic_eval_dataset(args.dataset_dir, compact=args.compact_synthetic)

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    try:
        report = evaluate_dataset(
            args.dataset_dir,
            models=models,
            vlm_base_url=args.vlm_url,
            skip_vlm=args.skip_vlm,
            run_sweeps=not args.no_sweep,
            max_per_track=(args.max_per_track or None),
        )
    except (PolicyError, VLMProviderError, ValueError) as exc:
        print(f"Eval runner aborted: {exc}", file=sys.stderr)
        return 2 if isinstance(exc, PolicyError) else 4
    out_dir = args.output_dir or (args.dataset_dir / "reports")
    out_dir.mkdir(parents=True, exist_ok=True)
    ts_slug = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    json_path = out_dir / f"eval_report_{ts_slug}.json"
    md_path = out_dir / f"eval_report_{ts_slug}.md"
    json_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    md_text = format_markdown_report(report)
    md_path.write_text(md_text, encoding="utf-8")
    print(md_text)
    print(f"Saved JSON report: {json_path}")
    print(f"Saved Markdown report: {md_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
