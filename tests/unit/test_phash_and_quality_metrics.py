"""Unit tests for pinned phash_dct64_v1, RAW preview extraction, and chunked Hamming search."""

from __future__ import annotations

import base64
import errno
import io
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

from photo_library_agent.contracts import ArchiveItemRecord
from photo_library_agent.db import LibraryDB
from photo_library_agent.errors import VolumeIOError
from photo_library_agent.tools import media_decoder
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.media_decoder import (
    PHASH_ALGO_VERSION,
    CorruptedImageError,
    DecodedImageInfo,
    DecodedPhashInfo,
    QualityMetrics,
    chunked_hamming_similarity,
    compute_phash_dct64_v1,
    compute_phash_from_bytes,
    compute_quality_metrics,
    decode_phash_batch,
    decode_pixel_hashes_batch,
    encode_image_for_vlm,
    extract_raw_preview_and_phash,
    extract_raw_previews_and_phashes_batch,
    int64_to_uint64,
    iter_hamming_similarity_chunks,
    open_decode_pool,
    uint64_to_int64,
)
from tests.fixtures.synthetic import write_synthetic_dng


def _draw_textured_scene(size: tuple[int, int] = (512, 384)) -> Image.Image:
    w, h = size
    img = Image.new("RGB", (w, h), (22, 38, 72))
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, w, h // 2], fill=(220, 175, 110))
    draw.ellipse([w // 6, h // 6, w // 2, h // 2], fill=(240, 235, 120))
    draw.polygon([(w // 3, h), (2 * w // 3, h // 3), (w, h)], fill=(45, 95, 52))
    draw.rectangle([w // 12, int(h * 0.65), w // 3, h - 10], fill=(165, 50, 40))
    return img


def test_phash_dct64_v1_determinism_resize_recompress_and_orientation(tmp_path: Path) -> None:
    assert PHASH_ALGO_VERSION == "phash_dct64_v1"
    scene = _draw_textured_scene((512, 384))

    orig = tmp_path / "orig.jpg"
    scene.save(orig, format="JPEG", quality=95)

    resized = tmp_path / "resized.jpg"
    scene.resize((256, 192), Image.Resampling.BICUBIC).save(resized, format="JPEG", quality=60)

    reencoded_png = tmp_path / "lossless.png"
    scene.save(reencoded_png, format="PNG")

    # Save rotated raw pixels with EXIF Orientation=6 (Rotate 90 CW -> must transpose to upright).
    rotated_raw = scene.rotate(90, expand=True)
    exif = rotated_raw.getexif()
    exif[0x0112] = 6
    oriented_jpg = tmp_path / "oriented.jpg"
    rotated_raw.save(oriented_jpg, format="JPEG", quality=90, exif=exif.tobytes())

    distinct = tmp_path / "distinct.jpg"
    Image.new("RGB", (512, 384), (10, 10, 10)).save(distinct, format="JPEG")
    d_draw = Image.new("RGB", (512, 384), (20, 20, 20))
    dd = ImageDraw.Draw(d_draw)
    dd.rectangle([0, 0, 256, 384], fill=(240, 240, 240))
    d_draw.save(distinct, format="JPEG")

    h_orig = compute_phash_dct64_v1(orig)
    h_orig_2 = compute_phash_dct64_v1(orig)
    h_resized = compute_phash_dct64_v1(resized)
    h_png = compute_phash_dct64_v1(reencoded_png)
    h_oriented = compute_phash_dct64_v1(oriented_jpg)
    h_distinct = compute_phash_dct64_v1(distinct)

    assert h_orig == h_orig_2
    assert h_orig.width == 512 and h_orig.height == 384
    assert h_oriented.width == 512 and h_oriented.height == 384

    sims = chunked_hamming_similarity(
        np.array([h_orig.perceptual_hash_u64], dtype=np.uint64),
        np.array(
            [
                h_orig_2.perceptual_hash_u64,
                h_resized.perceptual_hash_u64,
                h_png.perceptual_hash_u64,
                h_oriented.perceptual_hash_u64,
                h_distinct.perceptual_hash_u64,
            ],
            dtype=np.uint64,
        ),
        chunk_size=32,
    )[0]
    assert sims[0] == pytest.approx(1.0)
    assert sims[1] >= 0.90
    assert sims[2] >= 0.90
    assert sims[3] >= 0.90
    assert sims[4] < 0.80


def test_uint64_sqlite_int64_round_trip_preserves_high_bit(tmp_path: Path) -> None:
    high_bit_values = [
        0,
        1,
        (1 << 63) - 1,
        1 << 63,
        0xFFFFFFFFFFFFFFFF,
        0xDEADBEEFCAFEBABE,
        0x8000000000000001,
    ]
    db_path = tmp_path / "phash_roundtrip.db"
    with LibraryDB(db_path) as db:
        for idx, u64 in enumerate(high_bit_values):
            signed = uint64_to_int64(u64)
            assert -(1 << 63) <= signed <= (1 << 63) - 1
            assert int64_to_uint64(signed) == u64
            db.upsert_archive_item(
                ArchiveItemRecord(
                    path=f"2026/01 Січень/2026-01-01/2026-01-01 (00-00-{idx:02d}).jpg",
                    media_type="photo",
                    format_ext=".jpg",
                    size=100,
                    mtime=100,
                    original_sha256=f"{idx:064x}",
                    perceptual_hash=signed,
                    date_precision="exact",
                    date_source="internal_exif",
                    updated_at="2026-01-01T00:00:00+02:00",
                )
            )
        rows = db.list_archive_items()
        restored = [
            int64_to_uint64(r.perceptual_hash) for r in rows if r.perceptual_hash is not None
        ]
        assert restored == high_bit_values


def test_chunked_hamming_search_against_over_10k_vectors_and_bounds() -> None:
    rng = np.random.default_rng(20261228)
    corpus = rng.integers(0, np.iinfo(np.uint64).max, size=10_500, dtype=np.uint64)
    base_vec = np.uint64(0x123456789ABCDEF0)
    corpus[4242] = base_vec
    corpus[7777] = base_vec ^ np.uint64(1)  # 1-bit delta -> 63/64 similarity
    corpus[9999] = ~base_vec  # 64-bit complement -> 0.0 similarity

    queries = np.array([base_vec, base_vec ^ np.uint64(0x3)], dtype=np.uint64)
    chunks = list(iter_hamming_similarity_chunks(queries, corpus, chunk_size=1))
    assert len(chunks) == 2
    assert chunks[0][1].shape == (1, 10_500)

    sims = chunked_hamming_similarity(queries, corpus, chunk_size=32)
    assert sims.shape == (2, 10_500)
    assert sims[0, 4242] == pytest.approx(1.0)
    assert sims[0, 7777] == pytest.approx(63.0 / 64.0)
    assert sims[0, 9999] == pytest.approx(0.0)

    with pytest.raises(ValueError, match="chunk_size"):
        list(iter_hamming_similarity_chunks(queries, corpus, chunk_size=0))
    with pytest.raises(ValueError, match="chunk_size"):
        list(iter_hamming_similarity_chunks(queries, corpus, chunk_size=33))


def test_raw_preview_extraction_present_absent_and_corrupt(tmp_path: Path) -> None:
    scene = _draw_textured_scene((256, 192))
    buf = io.BytesIO()
    scene.save(buf, format="JPEG", quality=90)
    preview_bytes = buf.getvalue()

    with_prev = write_synthetic_dng(
        tmp_path / "with_preview.dng",
        preview_size=(256, 192),
        preview_bytes=preview_bytes,
    )
    without_prev = write_synthetic_dng(tmp_path / "no_preview.dng")
    corrupt_prev = write_synthetic_dng(
        tmp_path / "corrupt_preview.dng",
        preview_size=(64, 48),
        preview_bytes=b"\xff\xd8\xff\xe0" + b"broken-jpeg-payload" * 5,
    )
    garbage_dng = tmp_path / "garbage.dng"
    garbage_dng.write_bytes(b"II*\x00" + b"badifd" * 20)

    with ExifToolBatchAdapter() as et:
        res_ok = extract_raw_preview_and_phash(with_prev, exiftool=et)
        assert isinstance(res_ok, DecodedPhashInfo)
        assert res_ok.width == 256 and res_ok.height == 192

        # Standalone without passed exiftool takes fallback cleanly too.
        res_ok_standalone = extract_raw_preview_and_phash(with_prev)
        assert res_ok_standalone == res_ok

        # Valid RAW lacking embedded preview keeps perceptual_hash=None cleanly (DEC-049).
        assert extract_raw_preview_and_phash(without_prev, exiftool=et) is None
        assert extract_raw_preview_and_phash(without_prev) is None

        with pytest.raises(CorruptedImageError):
            extract_raw_preview_and_phash(corrupt_prev, exiftool=et)

        with pytest.raises(CorruptedImageError):
            extract_raw_preview_and_phash(garbage_dng, exiftool=et)


def test_decode_phash_batch_uses_multiprocess_above_threshold(tmp_path: Path) -> None:
    scene = _draw_textured_scene((128, 96))
    paths = []
    for idx in range(10):
        p = tmp_path / f"img_{idx:02d}.jpg"
        scene.save(p, format="JPEG")
        paths.append(p)
    corrupt = tmp_path / "bad.jpg"
    corrupt.write_bytes(b"\xff\xd8\xff\xd9garbage")
    paths.append(corrupt)

    results = decode_phash_batch(paths)
    assert len(results) == 11
    hashes = {
        results[p].perceptual_hash_u64  # type: ignore[union-attr]
        for p in paths[:10]
        if isinstance(results[p], DecodedPhashInfo)
    }
    assert len(hashes) == 1
    assert isinstance(results[corrupt], CorruptedImageError)


def test_phash_alpha_compositing_decompression_bomb_rawpy_bitmap_and_volume_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. RGBA PNG alpha-over-black matches black-background RGB PNG cleanly.
    rgba = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    rgba_draw = ImageDraw.Draw(rgba)
    rgba_draw.rectangle([10, 10, 50, 50], fill=(220, 80, 40, 255))
    rgba_png = tmp_path / "alpha.png"
    rgba.save(rgba_png, format="PNG")

    black_bg = Image.new("RGBA", (64, 64), (0, 0, 0, 255))
    rgb_comp = Image.alpha_composite(black_bg, rgba).convert("RGB")
    rgb_png = tmp_path / "comp.png"
    rgb_comp.save(rgb_png, format="PNG")
    assert compute_phash_dct64_v1(rgba_png) == compute_phash_dct64_v1(rgb_png)

    # 2. Decompression bomb cap triggers CorruptedImageError on file and bytes decode.
    small_png = tmp_path / "bomb.png"
    Image.new("RGB", (40, 40), (10, 20, 30)).save(small_png, format="PNG")
    small_bytes = small_png.read_bytes()
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(CorruptedImageError, match=r"MAX_IMAGE_PIXELS|decompression bomb"):
        compute_phash_dct64_v1(small_png)
    with pytest.raises(CorruptedImageError, match=r"MAX_IMAGE_PIXELS|decompression bomb"):
        compute_phash_from_bytes(small_bytes, "bomb-bytes")
    monkeypatch.undo()

    # 3. Mocked rawpy ThumbFormat.BITMAP fallback returns DecodedPhashInfo when ExifTool has None.
    import rawpy

    dng_stub = write_synthetic_dng(tmp_path / "bitmap_raw.dng")
    bitmap_arr = np.full((32, 32, 3), 90, dtype=np.uint8)
    bitmap_arr[:16, :, :] = 200

    class _FakeRaw:
        def __enter__(self) -> _FakeRaw:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def extract_thumb(self) -> SimpleNamespace:
            return SimpleNamespace(format=rawpy.ThumbFormat.BITMAP, data=bitmap_arr)

    monkeypatch.setattr(rawpy, "imread", lambda _p: _FakeRaw())
    res_bitmap = extract_raw_preview_and_phash(dng_stub)
    assert isinstance(res_bitmap, DecodedPhashInfo)
    assert (res_bitmap.width, res_bitmap.height) == (32, 32)
    monkeypatch.undo()

    # 4. VolumeIOError propagates cleanly from raw extract and >8 worker batch pool.
    orig_lstat = Path.lstat

    def _eio_lstat(self: Path, *args: object, **kwargs: object) -> object:
        if self.name == "io_fail.dng":
            raise OSError(errno.EIO, "Device error")
        return orig_lstat(self)

    io_dng = tmp_path / "io_fail.dng"
    io_dng.write_bytes(b"stub")
    monkeypatch.setattr(Path, "lstat", _eio_lstat)
    with pytest.raises(VolumeIOError):
        extract_raw_preview_and_phash(io_dng)
    monkeypatch.undo()

    class _BoomFuture:
        def __init__(self, name: str) -> None:
            self.name = name

        def result(self) -> object:
            raise VolumeIOError(f"pool EIO on {self.name}")

    class _BoomPool:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> _BoomPool:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def submit(self, fn: object, p: Path) -> _BoomFuture:
            return _BoomFuture(p.name)

        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            return None

    monkeypatch.setattr(media_decoder, "ProcessPoolExecutor", _BoomPool)
    batch_10 = [small_png.with_name(f"b{i}.png") for i in range(10)]
    for p in batch_10:
        p.write_bytes(small_bytes)
    with pytest.raises(VolumeIOError, match="pool EIO"):
        decode_phash_batch(batch_10)


def test_quality_metrics_laplacian_blur_downscale_and_rec601_exposure(tmp_path: Path) -> None:
    # Sharp high-contrast pattern at 1600x1200 (downscaled to 1024x768) vs heavy Gaussian blur.
    yy, xx = np.indices((1200, 1600))
    sharp_arr = np.where(((yy // 8 + xx // 8) % 2) == 0, 220, 40).astype(np.uint8)
    sharp_rgb = np.stack([sharp_arr, sharp_arr, sharp_arr], axis=-1)
    sharp_img = Image.fromarray(sharp_rgb, mode="RGB")
    sharp_p = tmp_path / "sharp_hi.jpg"
    sharp_img.save(sharp_p, format="JPEG", quality=95)

    blurry_img = sharp_img.filter(ImageFilter.GaussianBlur(radius=16))
    blurry_p = tmp_path / "blurry_hi.jpg"
    blurry_img.save(blurry_p, format="JPEG", quality=95)

    q_sharp = compute_quality_metrics(sharp_p)
    q_blur = compute_quality_metrics(blurry_p)
    assert isinstance(q_sharp, QualityMetrics) and isinstance(q_blur, QualityMetrics)
    assert (q_sharp.width, q_sharp.height) == (1600, 1200)
    assert q_sharp.blur_laplacian_score > 250.0
    assert q_blur.blur_laplacian_score < 30.0
    assert q_sharp.exposure_clip_ratio < 0.05

    # Small crisp image (400x300 <= 1024px) must NOT be upscaled; uniform blur stays low.
    small_arr = np.where(
        ((np.indices((300, 400))[0] + np.indices((300, 400))[1]) % 2) == 0, 210, 35
    )
    small_rgb = np.stack([small_arr, small_arr, small_arr], axis=-1).astype(np.uint8)
    small_p = tmp_path / "small_sharp.png"
    Image.fromarray(small_rgb, mode="RGB").save(small_p, format="PNG")
    q_small = compute_quality_metrics(small_p)
    assert q_small is not None and (q_small.width, q_small.height) == (400, 300)
    assert q_small.blur_laplacian_score > 1000.0

    # Normal dark night scene (Y around 25, well above Y<=10) must NOT be flagged as black clip.
    night_arr = np.full((200, 300, 3), 26, dtype=np.uint8)
    night_arr[40:60, 40:60] = (230, 210, 150)  # streetlamps
    night_p = tmp_path / "night_ok.jpg"
    Image.fromarray(night_arr, mode="RGB").save(night_p, format="JPEG", quality=95)
    q_night = compute_quality_metrics(night_p)
    assert q_night is not None and q_night.dark_ratio < 0.10 and q_night.exposure_clip_ratio < 0.10

    # Truly clipped black (Y <= 10) and white (Y >= 245) images report >= 0.99 clip_ratio.
    black_p = tmp_path / "black_clip.png"
    Image.new("RGB", (100, 100), (4, 4, 4)).save(black_p, format="PNG")
    white_p = tmp_path / "white_clip.png"
    Image.new("RGB", (100, 100), (250, 250, 250)).save(white_p, format="PNG")
    q_black = compute_quality_metrics(black_p)
    q_white = compute_quality_metrics(white_p)
    assert q_black is not None and q_black.dark_ratio == pytest.approx(1.0)
    assert q_white is not None and q_white.bright_ratio == pytest.approx(1.0)

    # VLM encoding caps >768px without upscaling <=768px images.
    b64_big = encode_image_for_vlm(sharp_p, max_edge_px=768)
    b64_small = encode_image_for_vlm(small_p, max_edge_px=768)
    assert b64_big is not None and b64_small is not None
    with Image.open(io.BytesIO(base64.b64decode(b64_big))) as enc_big:
        assert max(enc_big.size) == 768
    with Image.open(io.BytesIO(base64.b64decode(b64_small))) as enc_small:
        assert enc_small.size == (400, 300)


def test_dec049_raw_preview_quality_threshold_and_vlm_encoding(tmp_path: Path) -> None:
    low_prev = write_synthetic_dng(
        tmp_path / "low_thumb.dng", preview_size=(640, 480), preview_color=(80, 90, 100)
    )
    buf_hi = io.BytesIO()
    _draw_textured_scene((1280, 960)).save(buf_hi, format="JPEG", quality=92)
    hi_prev = write_synthetic_dng(
        tmp_path / "hi_thumb.dng", preview_size=(1280, 960), preview_bytes=buf_hi.getvalue()
    )
    no_prev = write_synthetic_dng(tmp_path / "absent.dng")
    bad_prev = write_synthetic_dng(
        tmp_path / "corrupt.dng",
        preview_size=(1280, 960),
        preview_bytes=b"\xff\xd8\xffbroken-raw-preview" * 8,
    )

    with ExifToolBatchAdapter() as et:
        # Low-res (< 1024px) incl. exact 1023px skips deterministic metrics while encoding for VLM.
        edge_1023 = write_synthetic_dng(
            tmp_path / "edge_1023.dng", preview_size=(1023, 768), preview_color=(80, 90, 100)
        )
        edge_1024 = write_synthetic_dng(
            tmp_path / "edge_1024.dng",
            preview_size=(1024, 768),
            preview_bytes=buf_hi.getvalue(),
        )
        assert compute_quality_metrics(low_prev, is_raw=True, exiftool=et) is None
        assert compute_quality_metrics(edge_1023, is_raw=True, exiftool=et) is None
        assert encode_image_for_vlm(low_prev, is_raw=True, exiftool=et) is not None

        # High-res (>= 1024px) RAW evaluates deterministic metrics cleanly.
        q_hi = compute_quality_metrics(hi_prev, is_raw=True, exiftool=et)
        q_1024 = compute_quality_metrics(edge_1024, is_raw=True, exiftool=et)
        assert q_hi is not None and (q_hi.width, q_hi.height) == (1280, 960)
        assert q_1024 is not None and (q_1024.width, q_1024.height) == (1280, 960)

        # Absent preview returns None safely on both paths.
        assert compute_quality_metrics(no_prev, is_raw=True, exiftool=et) is None
        assert encode_image_for_vlm(no_prev, is_raw=True, exiftool=et) is None

        # Corrupt preview raises CorruptedImageError on both paths.
        with pytest.raises(CorruptedImageError):
            compute_quality_metrics(bad_prev, is_raw=True, exiftool=et)
        with pytest.raises(CorruptedImageError):
            encode_image_for_vlm(bad_prev, is_raw=True, exiftool=et)


def test_rec601_non_gray_cutoffs_and_exact_3x3_reflect_laplacian_variance(tmp_path: Path) -> None:
    # Non-gray green-heavy pixels verifying exact Rec.601 Y = rint(0.299R + 0.587G + 0.114B):
    # RGB(0, 17, 0) -> Y = rint(9.979) = 10 -> dark_ratio == 1.0 (<= 10)
    # RGB(0, 19, 0) -> Y = rint(11.153) = 11 -> dark_ratio == 0.0 (> 10)
    # RGB(0, 255, 255) -> Y = 0.587*255 + 0.114*255 = 178.755 -> 179 (bright_ratio == 0.0!)
    # RGB(255, 255, 160) -> Y = 244.275 -> rint 244 -> bright_ratio == 0.0 (< 245)
    # RGB(255, 255, 170) -> Y = 245.415 -> rint 245 -> bright_ratio == 1.0 (>= 245)
    cases = [
        ((0, 17, 0), 1.0, 0.0),
        ((0, 19, 0), 0.0, 0.0),
        ((0, 255, 255), 0.0, 0.0),
        ((255, 255, 160), 0.0, 0.0),
        ((255, 255, 170), 0.0, 1.0),
    ]
    for idx, (rgb, exp_dark, exp_bright) in enumerate(cases):
        p = tmp_path / f"rec601_{idx}.png"
        Image.new("RGB", (16, 16), rgb).save(p, format="PNG")
        q = compute_quality_metrics(p)
        assert q is not None
        assert q.dark_ratio == pytest.approx(exp_dark), rgb
        assert q.bright_ratio == pytest.approx(exp_bright), rgb

    # Verify exact 3x3 discrete Laplacian interior variance formula on non-square RGB matrix.
    rng = np.random.default_rng(12345)
    arr = rng.integers(20, 230, size=(32, 48, 3), dtype=np.uint8)
    mat_p = tmp_path / "exact_lap.png"
    Image.fromarray(arr, mode="RGB").save(mat_p, format="PNG")
    q_mat = compute_quality_metrics(mat_p)
    assert q_mat is not None

    arr_f = arr.astype(np.float32)
    gray = 0.299 * arr_f[:, :, 0] + 0.587 * arr_f[:, :, 1] + 0.114 * arr_f[:, :, 2]
    expected_interior_lap = (
        gray[:-2, 1:-1] + gray[2:, 1:-1] + gray[1:-1, :-2] + gray[1:-1, 2:] - 4.0 * gray[1:-1, 1:-1]
    )
    expected_var = float(np.var(expected_interior_lap, dtype=np.float64))
    assert q_mat.blur_laplacian_score == pytest.approx(expected_var, rel=1e-6)


def test_batch_raw_preview_phashes_and_persistent_decode_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify batched ExifTool RAW pHashes, pool abort cancel_futures & rawpy VolumeIOError."""
    raw_ok = write_synthetic_dng(
        tmp_path / "ok.dng", preview_size=(160, 120), preview_color=(45, 90, 150)
    )
    raw_none = write_synthetic_dng(tmp_path / "none.dng")
    raw_bad = tmp_path / "bad.dng"
    raw_bad.write_bytes(b"corrupt-dng-header")

    with ExifToolBatchAdapter() as et:
        res = extract_raw_previews_and_phashes_batch([raw_bad, raw_ok, raw_none], exiftool=et)
        assert isinstance(res[raw_ok], DecodedPhashInfo)
        assert res[raw_none] is None
        assert isinstance(res[raw_bad], CorruptedImageError)

    # Reuse one open_decode_pool across two >8-file batches without worker recycling deadlocks
    pngs: list[Path] = []
    for i in range(10):
        p = tmp_path / f"pool_{i:02d}.png"
        Image.new("RGB", (24, 24), (10 + i * 20, 80, 120)).save(p, format="PNG")
        pngs.append(p)
    with open_decode_pool() as pool:
        first_pix = decode_pixel_hashes_batch(pngs, include_phash=True, pool=pool)
        second_ph = decode_phash_batch(pngs, pool=pool)
    assert all(isinstance(first_pix[p], DecodedImageInfo) for p in pngs)
    assert all(isinstance(second_ph[p], DecodedPhashInfo) for p in pngs)

    # VolumeIOError from batch ExifTool adapter must propagate loudly
    class _BoomExifTool:
        def extract_raw_previews_batch(
            self, _paths: list[Path]
        ) -> tuple[dict[Path, bytes | None], dict[Path, Exception]]:
            raise VolumeIOError("simulated volume I/O")

    with pytest.raises(VolumeIOError, match="simulated volume"):
        extract_raw_previews_and_phashes_batch([raw_ok], exiftool=_BoomExifTool())  # type: ignore[arg-type]

    # rawpy OSError with _VOLUME_ERRNOS (EIO) raises VolumeIOError rather than CorruptedImageError
    import rawpy

    def _raise_rawpy_eio(_p: str) -> object:
        raise OSError(errno.EIO, "Raw device I/O error")

    monkeypatch.setattr(rawpy, "imread", _raise_rawpy_eio)
    with pytest.raises(VolumeIOError, match="Volume I/O"):
        extract_raw_preview_and_phash(raw_none)
    monkeypatch.undo()

    # open_decode_pool cancels queued futures when aborted with VolumeIOError
    shutdown_calls: list[dict[str, object]] = []

    class _AbortFuture:
        def result(self) -> object:
            raise VolumeIOError("pool decode EIO")

    class _TrackingPool:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def submit(self, _fn: object, _p: Path) -> _AbortFuture:
            return _AbortFuture()

        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            shutdown_calls.append({"wait": wait, "cancel_futures": cancel_futures})

    monkeypatch.setattr(media_decoder, "ProcessPoolExecutor", _TrackingPool)
    with pytest.raises(VolumeIOError, match="pool decode EIO"), open_decode_pool() as pool2:
        decode_pixel_hashes_batch(pngs, include_phash=True, pool=pool2)  # type: ignore[arg-type]
    assert shutdown_calls == [{"wait": True, "cancel_futures": True}]
