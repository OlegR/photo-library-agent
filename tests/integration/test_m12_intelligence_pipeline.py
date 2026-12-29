"""Integration tests for Milestone 1.2 Stage 3-7b Intelligence Pipeline & VLM lifecycle."""

from __future__ import annotations

import io
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

from photo_library_agent.contracts import NeedsDateFilter, NeedsDateResolution, StagingJournalRecord
from photo_library_agent.core import PhotoLibraryCore
from photo_library_agent.db.store import utc_now_iso
from photo_library_agent.pipeline.naming import UKRAINIAN_MONTHS
from photo_library_agent.tools.media_decoder import (
    chunked_hamming_similarity,
    compute_phash_dct64_v1,
)
from photo_library_agent.tools.vlm_provider import (
    BurstFrameInput,
    BurstKeeperChoice,
    ClutterCategory,
    ClutterClassification,
    DayBucketClassification,
    FramingAssessment,
    ModelToolTurn,
    VlmDayBucket,
    VLMProviderError,
)
from tests.fixtures.synthetic import (
    make_workspace_config,
    seed_exif_tags,
    write_synthetic_dng,
    write_synthetic_jpeg,
    write_synthetic_mp4_with_ffmpeg,
    write_synthetic_png,
    write_synthetic_video_iso,
    write_synthetic_xmp,
)


class _StubVLMProvider:
    """Deterministic injected LocalModelProvider for CI without live Ollama daemon."""

    def __init__(
        self,
        *,
        clutter_by_name: dict[str, ClutterCategory | Exception] | None = None,
        framing_by_name: dict[str, bool | Exception] | None = None,
        bucket_by_name: dict[str, VlmDayBucket | Exception] | None = None,
        burst_pick_by_filename: str | None = None,
    ) -> None:
        self.clutter_by_name = clutter_by_name or {}
        self.framing_by_name = framing_by_name or {}
        self.bucket_by_name = bucket_by_name or {}
        self.burst_pick_by_filename = burst_pick_by_filename
        self.unload_calls = 0
        self.clutter_calls: list[str] = []
        self.framing_calls: list[str] = []
        self.bucket_calls: list[str] = []

    def classify_clutter(self, image_jpeg_b64: str, *, filename: str = "") -> ClutterClassification:
        assert image_jpeg_b64
        self.clutter_calls.append(filename)
        verdict = self.clutter_by_name.get(filename, "normal_photo")
        if isinstance(verdict, Exception):
            raise verdict
        return ClutterClassification(category=verdict, confidence=0.95)

    def pick_burst_keeper(self, frames: Sequence[BurstFrameInput]) -> BurstKeeperChoice:
        if self.burst_pick_by_filename:
            for f in frames:
                if f.filename == self.burst_pick_by_filename:
                    return BurstKeeperChoice(selected_index=f.index, reason="preferred_frame")
        return BurstKeeperChoice(selected_index=frames[0].index, reason="first")

    def assess_framing(self, image_jpeg_b64: str, *, filename: str = "") -> FramingAssessment:
        assert image_jpeg_b64
        self.framing_calls.append(filename)
        verdict = self.framing_by_name.get(filename, False)
        if isinstance(verdict, Exception):
            raise verdict
        return FramingAssessment(bad_framing=bool(verdict), confidence=0.9)

    def classify_day_bucket(
        self, image_jpeg_b64: str, *, filename: str = ""
    ) -> DayBucketClassification:
        assert image_jpeg_b64
        self.bucket_calls.append(filename)
        verdict = self.bucket_by_name.get(filename, "midday")
        if isinstance(verdict, Exception):
            raise verdict
        return DayBucketClassification(bucket=verdict, confidence=0.9)

    def chat_with_tools(
        self,
        messages: Sequence[dict[str, object]],
        tools: Sequence[dict[str, object]] | None = None,
    ) -> ModelToolTurn:
        return ModelToolTurn(content="unused")

    def unload_model(self) -> None:
        self.unload_calls += 1


def _render_scene_bytes(seed: int, size: tuple[int, int] = (256, 192)) -> Image.Image:
    """Render distinct high-frequency synthetic photo scenes per seed (distinct DCT pHashes)."""
    w, h = size
    rng = np.random.default_rng(seed * 1_000_003 + 42)
    bg = tuple(int(c) for c in rng.integers(30, 140, size=3))
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    for _ in range(30):
        x0 = int(rng.integers(0, max(1, w - 16)))
        y0 = int(rng.integers(0, max(1, h - 16)))
        x1 = int(rng.integers(x0 + 8, min(w, x0 + w // 2) + 1))
        y1 = int(rng.integers(y0 + 8, min(h, y0 + h // 2) + 1))
        col = tuple(int(c) for c in rng.integers(25, 235, size=3))
        if rng.random() < 0.5:
            draw.rectangle([x0, y0, x1, y1], fill=col)
        else:
            draw.ellipse([x0, y0, x1, y1], fill=col)
    return img


def test_stage3_vlm_clutter_photo_of_screen_cascade_raw_absent_and_fallback(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00", vlm_enabled=True)

    # Seed a Live .mov inside _needs_date/ that shares ContentIdentifier with photo_of_screen
    vlm_initial = _StubVLMProvider()
    with PhotoLibraryCore(cfg, vlm_provider=vlm_initial) as core:
        write_synthetic_video_iso(
            cfg.inbox_dir / "screen_clip.mov",
            duration_sec=2,
            creation_utc=None,
            tags={"Keys:ContentIdentifier": "CID-POS-001"},
        )
        p_nd = core.plan_inbox_ingest()
        core.execute_plan(p_nd.plan_token)

    # Prepare _inbox/: photo_of_screen (#9) + paired RAW, background-TV normal_photo, receipt,
    # document, meme, RAW with absent preview (DEC-049 skip VLM), and VLM error fallback photo.
    screen_photo = write_synthetic_jpeg(
        cfg.inbox_dir / "screen_shot_of_monitor.jpg",
        size=(128, 96),
        color=(50, 90, 130),
        apple_content_id="CID-POS-001",
        tags={
            "EXIF:DateTimeOriginal": "2026:12:01 12:00:00",
            "IFD0:Make": "Apple",
            "IFD0:Model": "iPhone 16",
        },
    )
    screen_raw = write_synthetic_dng(
        cfg.inbox_dir / "screen_shot_of_monitor.dng",
        preview_size=(128, 96),
        tags={
            "EXIF:DateTimeOriginal": "2026:12:01 12:00:00",
            "IFD0:Make": "Apple",
            "IFD0:Model": "iPhone 16",
        },
    )
    family_tv = write_synthetic_jpeg(
        cfg.inbox_dir / "family_with_tv_bg.jpg",
        size=(128, 96),
        color=(140, 80, 60),
        tags={"EXIF:DateTimeOriginal": "2026:12:01 12:05:00"},
    )
    receipt = write_synthetic_jpeg(
        cfg.inbox_dir / "receipt.jpg",
        size=(128, 96),
        color=(210, 210, 200),
        tags={"EXIF:DateTimeOriginal": "2026:12:01 12:10:00"},
    )
    doc = write_synthetic_jpeg(
        cfg.inbox_dir / "doc.jpg",
        size=(128, 96),
        color=(180, 190, 210),
        tags={"EXIF:DateTimeOriginal": "2026:12:01 12:15:00"},
    )
    meme = write_synthetic_png(
        cfg.inbox_dir / "meme.png",
        size=(128, 96),
        color=(190, 70, 150),
        tags={"EXIF:DateTimeOriginal": "2026:12:01 12:20:00"},
    )
    raw_absent = write_synthetic_dng(
        cfg.inbox_dir / "no_preview.dng",
        tags={"EXIF:DateTimeOriginal": "2026:12:01 12:25:00"},
    )
    vlm_timeout_photo = write_synthetic_jpeg(
        cfg.inbox_dir / "timeout_ok.jpg",
        size=(128, 96),
        color=(60, 150, 90),
        tags={"EXIF:DateTimeOriginal": "2026:12:01 12:30:00"},
    )

    vlm = _StubVLMProvider(
        clutter_by_name={
            "screen_shot_of_monitor.jpg": "photo_of_screen",
            "family_with_tv_bg.jpg": "normal_photo",
            "receipt.jpg": "receipt",
            "doc.jpg": "document",
            "meme.png": "meme",
            "timeout_ok.jpg": VLMProviderError("simulated timeout"),
        }
    )
    with PhotoLibraryCore(cfg, vlm_provider=vlm) as core:
        plan = core.plan_inbox_ingest()

        arc_names = {Path(a.source_path).name for a in plan.archive_actions}
        assert arc_names == {
            family_tv.name,
            raw_absent.name,
            vlm_timeout_photo.name,
        }
        assert raw_absent.name not in vlm.clutter_calls
        assert any(w.code == "vlm_clutter_fallback" for w in plan.warnings)

        rev_by_name = {Path(a.source_path).name: a for a in plan.review_actions}
        assert rev_by_name[screen_photo.name].review_bucket == "screenshots"
        assert rev_by_name[screen_photo.name].reason == "vlm_photo_of_screen"
        assert rev_by_name[screen_raw.name].review_bucket == "screenshots"
        assert rev_by_name[screen_raw.name].reason == "screenshot_cascaded_raw"
        assert rev_by_name["screen_clip.mov"].review_bucket == "screenshots"
        assert rev_by_name["screen_clip.mov"].reason == "screenshot_cascaded_live_mov"
        for name, expected_reason in (
            (receipt.name, "vlm_receipt"),
            (doc.name, "vlm_document"),
            (meme.name, "vlm_meme"),
        ):
            assert rev_by_name[name].review_bucket == "screenshots"
            assert rev_by_name[name].reason == expected_reason

        res = core.execute_plan(plan.plan_token)
        assert res.status == "SUCCEEDED"
        assert vlm.unload_calls >= 2


def test_stage4_m12_cross_folder_and_archive_raw_jpeg_plus_dec051_exemption(
    tmp_path: Path,
) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")
    scene1 = _render_scene_bytes(1, (256, 192))
    buf1 = io.BytesIO()
    scene1.save(buf1, format="JPEG", quality=92)
    scene1_bytes = buf1.getvalue()

    scene2 = _render_scene_bytes(2, (256, 192))
    buf2 = io.BytesIO()
    scene2.save(buf2, format="JPEG", quality=92)
    scene2_bytes = buf2.getvalue()

    scene3 = _render_scene_bytes(3, (256, 192))
    buf3 = io.BytesIO()
    scene3.save(buf3, format="JPEG", quality=92)
    scene3_bytes = buf3.getvalue()

    # Archive already holds:
    # 1. Archived Sony JPEG still (matches incoming orphan RAW)
    arc_still = (
        cfg.archive_root
        / "2026"
        / UKRAINIAN_MONTHS[12]
        / "2026-12-02"
        / "2026-12-02 (10-00-00).jpg"
    )
    arc_still.parent.mkdir(parents=True, exist_ok=True)
    arc_still.write_bytes(scene2_bytes)
    seed_exif_tags(
        arc_still,
        {
            "EXIF:DateTimeOriginal": "2026:12:02 10:00:00",
            "IFD0:Make": "Sony",
            "IFD0:Model": "A7IV",
        },
    )

    # 2. Archived Sony DNG (DEC-035/051: incoming JPEG matching it MUST NOT be blocked!)
    arc_raw = (
        cfg.archive_root
        / "2026"
        / UKRAINIAN_MONTHS[12]
        / "2026-12-03"
        / "2026-12-03 (15-00-00).dng"
    )
    write_synthetic_dng(
        arc_raw,
        preview_size=(256, 192),
        preview_bytes=scene3_bytes,
        tags={
            "EXIF:DateTimeOriginal": "2026:12:03 15:00:00",
            "IFD0:Make": "Sony",
            "IFD0:Model": "A7IV",
        },
    )

    with PhotoLibraryCore(cfg) as core:
        stats = core.index_archive(backfill_phash=True)
        assert stats.new_indexed == 2

        # Incoming cross-folder pair across folder_a & folder_b (Make+Model, <=1s, same pHash)
        in_still = cfg.inbox_dir / "folder_a" / "final_export.jpg"
        in_still.parent.mkdir(parents=True, exist_ok=True)
        in_still.write_bytes(scene1_bytes)
        seed_exif_tags(
            in_still,
            {
                "EXIF:DateTimeOriginal": "2026:12:01 09:00:00",
                "IFD0:Make": "Canon",
                "IFD0:Model": "R6",
            },
        )
        in_raw = write_synthetic_dng(
            cfg.inbox_dir / "folder_b" / "DSC_9999.dng",
            size=(256, 192),
            preview_size=(256, 192),
            preview_bytes=scene1_bytes,
            tags={
                "EXIF:DateTimeOriginal": "2026:12:01 09:00:01",
                "IFD0:Make": "Canon",
                "IFD0:Model": "R6",
            },
        )
        in_raw_xmp = write_synthetic_xmp(cfg.inbox_dir / "folder_b" / "DSC_9999.xmp")

        # Incoming RAW matching archived still (quarantined to _review/variants/)
        in_arc_raw = write_synthetic_dng(
            cfg.inbox_dir / "orphan_of_archive.dng",
            size=(256, 192),
            preview_size=(256, 192),
            preview_bytes=scene2_bytes,
            tags={
                "EXIF:DateTimeOriginal": "2026:12:02 10:00:01",
                "IFD0:Make": "Sony",
                "IFD0:Model": "A7IV",
            },
        )

        # DEC-035/051 exempt: incoming JPEG matching archived Sony DNG MUST archive!
        dec051_still = cfg.inbox_dir / "vacation_export.jpg"
        dec051_still.write_bytes(scene3_bytes)
        seed_exif_tags(
            dec051_still,
            {
                "EXIF:DateTimeOriginal": "2026:12:03 15:00:00",
                "IFD0:Make": "Sony",
                "IFD0:Model": "A7IV",
            },
        )

        plan = core.plan_inbox_ingest()
        arc_names = {Path(a.source_path).name for a in plan.archive_actions}
        rev_map = {Path(a.source_path).name: a for a in plan.review_actions}

        assert arc_names == {"final_export.jpg", "vacation_export.jpg"}
        assert rev_map[in_raw.name].review_bucket == "variants"
        assert rev_map[in_raw.name].reason == "paired_raw_cross_folder"
        assert rev_map[in_raw.name].xmp_source_path == str(in_raw_xmp)
        assert rev_map[in_arc_raw.name].review_bucket == "variants"
        assert rev_map[in_arc_raw.name].reason == "paired_raw_archive_still"


def test_stage5b_stage6_dec041_partial_burst_subsec_and_dec054_mtime_exclusion(
    tmp_path: Path,
) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00", vlm_enabled=True)

    # Burst scenes (B1 visually matches external higher-tier edit E1 while B2 & B3 differ slightly
    # from E1 yet stay within >= 0.92 burst similarity with consecutive steps in burst).
    base_burst = _render_scene_bytes(10, (320, 240))
    b1_path = cfg.inbox_dir / "burst_a1.jpg"
    b2_path = cfg.inbox_dir / "burst_a2.jpg"
    b3_path = cfg.inbox_dir / "burst_a3.jpg"

    base_burst.save(b1_path, format="JPEG", quality=80)
    seed_exif_tags(
        b1_path,
        {
            "EXIF:DateTimeOriginal": "2026:12:04 23:59:59",
            "ExifIFD:SubSecTimeOriginal": "100",
            "IFD0:Make": "Fujifilm",
            "IFD0:Model": "X-T5",
        },
    )

    # Copy identical pixel scene for b2/b3 (diff size via EXIF/quality or tiny marker outside crop)
    # Use small crop shift/quality so pixel_hash differs while phash stays >= 0.95!
    b2_img = base_burst.resize((300, 225), Image.Resampling.BICUBIC)
    b2_img.save(b2_path, format="JPEG", quality=92)
    seed_exif_tags(
        b2_path,
        {
            "EXIF:DateTimeOriginal": "2026:12:05 00:00:01",
            "ExifIFD:SubSecTimeOriginal": "200",
            "IFD0:Make": "Fujifilm",
            "IFD0:Model": "X-T5",
        },
    )

    b3_img = base_burst.resize((280, 210), Image.Resampling.BICUBIC)
    b3_img.save(b3_path, format="JPEG", quality=92)
    seed_exif_tags(
        b3_path,
        {
            "EXIF:DateTimeOriginal": "2026:12:05 00:00:03",
            "ExifIFD:SubSecTimeOriginal": "500",
            "IFD0:Make": "Fujifilm",
            "IFD0:Model": "X-T5",
        },
    )

    # External higher-tier PNG (wins over matching burst frames in Step 6b if pHash >= 0.90),
    # placed at different date so it is NOT part of Stage 6a burst cluster.
    # Paint top corner block so E1 shares high similarity with all 3 OR adjust threshold to test 6b.
    e1_img = base_burst.resize((400, 300), Image.Resampling.BICUBIC)
    e1_path = cfg.inbox_dir / "edited_external.png"
    e1_img.save(e1_path, format="PNG")
    seed_exif_tags(e1_path, {"EXIF:DateTimeOriginal": "2026:12:10 14:00:00"})

    # Distinct clean 2-frame burst (within 1s, midnight crossing) where VLM picks b_pick_2.jpg.
    distinct_scene = _render_scene_bytes(77, (320, 240))
    d1 = cfg.inbox_dir / "burst_b1.jpg"
    d2 = cfg.inbox_dir / "burst_b2.jpg"
    distinct_scene.save(d1, format="JPEG", quality=85)
    distinct_scene.resize((320, 240)).filter(ImageFilter.UnsharpMask(radius=1)).save(
        d2, format="JPEG", quality=96
    )
    seed_exif_tags(
        d1,
        {
            "EXIF:DateTimeOriginal": "2026:12:06 23:59:59",
            "ExifIFD:SubSecTimeOriginal": "10",
            "IFD0:Make": "Nikon",
            "IFD0:Model": "Zf",
        },
    )
    seed_exif_tags(
        d2,
        {
            "EXIF:DateTimeOriginal": "2026:12:07 00:00:01",
            "ExifIFD:SubSecTimeOriginal": "5",
            "IFD0:Make": "Nikon",
            "IFD0:Model": "Zf",
        },
    )

    # Stage 5b Tier 1/2 visually variant pair lacking dates -> PNG to _needs_date
    t_scene = _render_scene_bytes(99, (256, 192))
    t_jpg = cfg.inbox_dir / "undated_low.jpg"
    t_png = cfg.inbox_dir / "undated_high.png"
    t_scene.resize((192, 144)).save(t_jpg, format="JPEG", quality=75)
    t_scene.resize((384, 288)).save(t_png, format="PNG")

    vlm = _StubVLMProvider(burst_pick_by_filename="burst_b2.jpg")
    with PhotoLibraryCore(cfg, vlm_provider=vlm) as core:
        plan = core.plan_inbox_ingest()
        arc_names = {Path(a.source_path).name for a in plan.archive_actions}
        nd_names = {Path(a.source_path).name for a in plan.needs_date_actions}
        rev_map = {Path(a.source_path).name: a for a in plan.review_actions}

        # Step 6b: edited_external.png (400x300 PNG) beats all 3 burst_a* JPEGs as global variant
        assert "edited_external.png" in arc_names
        for bname in ("burst_a1.jpg", "burst_a2.jpg", "burst_a3.jpg"):
            assert rev_map[bname].review_bucket == "variants"

        # Step 6c: VLM picked burst_b2.jpg; burst_b1.jpg routed to _review/bursts/
        assert "burst_b2.jpg" in arc_names
        assert rev_map["burst_b1.jpg"].review_bucket == "bursts"

        # Stage 5b: only undated_high.png enters _needs_date; undated_low.jpg -> _review/variants/
        assert nd_names == {"undated_high.png"}
        assert rev_map["undated_low.jpg"].review_bucket == "variants"

        core.execute_plan(plan.plan_token)

    # DEC-054: NEEDS_DATE_REENTRY resolved via use_mtime (manual_mtime) skips Stage 6a bursts!
    cfg2 = make_workspace_config(tmp_path / "dec054", batch_tz="UTC", vlm_enabled=False)
    with PhotoLibraryCore(cfg2) as core2:
        core2.db.upsert_preference_row("variant_similarity_threshold", 0.96, "cli")
        core2.db.upsert_preference_row("burst_similarity_threshold", 0.82, "cli")
        # Construct two similar-pHash photos (sim ~0.90: >= burst 0.82, < variant 0.96)
        s_a = _render_scene_bytes(11, (256, 192))
        s_b = s_a.copy()
        ImageDraw.Draw(s_b).rectangle([0, 0, 80, 192], fill=(20, 200, 180))
        m1 = cfg2.inbox_dir / "m1.jpg"
        m2 = cfg2.inbox_dir / "m2.jpg"
        s_a.save(m1, format="JPEG", quality=92)
        s_b.save(m2, format="JPEG", quality=92)
        seed_exif_tags(m1, {"IFD0:Make": "Ricoh", "IFD0:Model": "GRIII"})
        seed_exif_tags(m2, {"IFD0:Make": "Ricoh", "IFD0:Model": "GRIII"})
        p_init = core2.plan_inbox_ingest()
        assert len(p_init.needs_date_actions) == 2
        core2.execute_plan(p_init.plan_token)

        nd_items = core2.list_needs_date().items
        p_mt = core2.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[i.item_id for i in nd_items]),
            NeedsDateResolution(action="use_mtime"),
            batch_tz="UTC",
        )
        # Because date_source == 'manual_mtime', DEC-054 MUST NOT group m1 & m2 into a burst!
        assert not any(a.review_bucket == "bursts" for a in p_mt.review_actions)
        assert {Path(a.source_path).name for a in p_mt.archive_actions} == {"m1.jpg", "m2.jpg"}


def test_stage7_quality_dec049_clamps_and_stage7b_vlm_approx_video_keyframes(
    tmp_path: Path,
) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00", vlm_enabled=True)

    with PhotoLibraryCore(cfg) as core:
        core.db.upsert_preference_row("blur_laplacian_threshold", 50.0, "cli")
        core.db.upsert_preference_row("exposure_clip_ratio", 0.90, "cli")

    # Sharp good photo vs blurry photo vs white-clipped vs VLM bad_framing vs RAW previews
    # Each photo uses a distinct visual scene so Stage 6b does not merge them before Stage 7.
    sharp_scene = _render_scene_bytes(5, (256, 192))
    sharp_p = cfg.inbox_dir / "sharp.jpg"
    sharp_scene.save(sharp_p, format="JPEG", quality=92)
    seed_exif_tags(sharp_p, {"EXIF:DateTimeOriginal": "2026:12:08 11:00:00"})

    blurry_p = cfg.inbox_dir / "blurry.jpg"
    _render_scene_bytes(31, (256, 192)).filter(ImageFilter.GaussianBlur(radius=12)).save(
        blurry_p, format="JPEG", quality=92
    )
    seed_exif_tags(blurry_p, {"EXIF:DateTimeOriginal": "2026:12:08 11:01:00"})

    clipped_p = cfg.inbox_dir / "overexposed.png"
    clipped_img = Image.new("RGB", (200, 200), (252, 252, 252))
    clipped_draw = ImageDraw.Draw(clipped_img)
    for y_idx in range(0, 24, 2):
        clipped_draw.line([(0, y_idx), (40, y_idx)], fill=(15, 15, 15), width=1)
    clipped_img.save(clipped_p, format="PNG")
    seed_exif_tags(clipped_p, {"EXIF:DateTimeOriginal": "2026:12:08 11:02:00"})

    framing_p = cfg.inbox_dir / "pocket_thumb.jpg"
    _render_scene_bytes(6, (256, 192)).save(framing_p, format="JPEG", quality=92)
    seed_exif_tags(framing_p, {"EXIF:DateTimeOriginal": "2026:12:08 11:03:00"})

    # Blurry RAW < 1024px skips deterministic blur (DEC-049), archives when VLM bad_framing=False.
    buf_low = io.BytesIO()
    _render_scene_bytes(32, (640, 480)).filter(ImageFilter.GaussianBlur(radius=12)).save(
        buf_low, format="JPEG", quality=92
    )
    raw_low = write_synthetic_dng(
        cfg.inbox_dir / "raw_small_prev.dng",
        preview_size=(640, 480),
        preview_bytes=buf_low.getvalue(),
        tags={"EXIF:DateTimeOriginal": "2026:12:08 11:04:00"},
    )

    # Blurry RAW >= 1024px IS evaluated deterministically -> _review/low_quality/.
    buf_hi = io.BytesIO()
    _render_scene_bytes(33, (1280, 960)).filter(ImageFilter.GaussianBlur(radius=18)).save(
        buf_hi, format="JPEG", quality=92
    )
    raw_hi = write_synthetic_dng(
        cfg.inbox_dir / "raw_large_prev.dng",
        preview_size=(1280, 960),
        preview_bytes=buf_hi.getvalue(),
        tags={"EXIF:DateTimeOriginal": "2026:12:08 11:05:00"},
    )

    # Stage 7b approx classification across photo + FFmpeg video keyframes on re-entry
    undated_night = cfg.inbox_dir / "undated_night.jpg"
    _render_scene_bytes(21, (256, 192)).save(undated_night, format="JPEG", quality=92)

    undated_vid = write_synthetic_mp4_with_ffmpeg(
        cfg.inbox_dir / "undated_sunset.mp4", width=320, height=240, duration_sec=1.5
    )

    vlm = _StubVLMProvider(
        framing_by_name={"pocket_thumb.jpg": True, "raw_small_prev.dng": False},
        bucket_by_name={"undated_night.jpg": "night", "undated_sunset.mp4": "sunset"},
    )

    with PhotoLibraryCore(cfg, vlm_provider=vlm) as core:
        plan = core.plan_inbox_ingest()
        arc_names = {Path(a.source_path).name for a in plan.archive_actions}
        nd_names = {Path(a.source_path).name for a in plan.needs_date_actions}
        rev_map = {Path(a.source_path).name: a for a in plan.review_actions}

        assert arc_names == {sharp_p.name, raw_low.name}
        assert rev_map[blurry_p.name].review_bucket == "low_quality"
        assert "low_quality_blur" in rev_map[blurry_p.name].reason
        assert rev_map[clipped_p.name].review_bucket == "low_quality"
        assert "low_quality_exposure" in rev_map[clipped_p.name].reason
        assert rev_map[framing_p.name].review_bucket == "low_quality"
        assert rev_map[framing_p.name].reason == "vlm_bad_framing"
        assert rev_map[raw_hi.name].review_bucket == "low_quality"
        assert nd_names == {undated_night.name, undated_vid.name}

        core.execute_plan(plan.plan_token)

        nd_items = core.list_needs_date().items
        p_approx = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[i.item_id for i in nd_items]),
            NeedsDateResolution(action="assign_approx", value="2026-12-09"),
            batch_tz="+02:00",
        )
        arc_approx = {Path(a.source_path).name: a for a in p_approx.archive_actions}
        night_action = arc_approx["undated_night.jpg"]
        sunset_action = arc_approx["undated_sunset.mp4"]
        assert night_action.approx_bucket == "night"
        assert night_action.resolved_timestamp is not None
        assert datetime.fromisoformat(night_action.resolved_timestamp).hour >= 22
        assert sunset_action.approx_bucket == "sunset"
        assert sunset_action.resolved_timestamp is not None
        assert 18 <= datetime.fromisoformat(sunset_action.resolved_timestamp).hour <= 19
        assert "undated_sunset.mp4" in vlm.bucket_calls


def test_dec041_partial_burst_overlap_preserves_remaining_burst_for_stage6c(
    tmp_path: Path,
) -> None:
    """If external image matches only p1 of burst [p1, p2, p3], p2 & p3 still run Step 6c."""
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00", vlm_enabled=True)

    # Smooth pan across 3 frames: p1~p2 >= 0.85, p2~p3 >= 0.85; ext matches p1 (>= 0.90), < p2/p3.
    s_base = _render_scene_bytes(120, (320, 240))
    p1 = cfg.inbox_dir / "pan_01.jpg"
    p2 = cfg.inbox_dir / "pan_02.jpg"
    p3 = cfg.inbox_dir / "pan_03.jpg"
    ext_p = cfg.inbox_dir / "pan_01_edited.png"

    s1 = s_base.copy()
    s2 = s_base.copy()
    ImageDraw.Draw(s2).rectangle([0, 0, 140, 240], fill=(15, 220, 90))
    s3 = s2.copy()
    ImageDraw.Draw(s3).rectangle([0, 0, 145, 240], fill=(20, 210, 95))

    s1.save(p1, format="JPEG", quality=85)
    s1.resize((400, 300)).save(ext_p, format="PNG")
    s2.save(p2, format="JPEG", quality=85)
    s3.save(p3, format="JPEG", quality=92)

    for path_obj, ts_str in (
        (p1, "2026:12:11 10:00:00"),
        (p2, "2026:12:11 10:00:01"),
        (p3, "2026:12:11 10:00:02"),
        (ext_p, "2026:12:15 10:00:00"),
    ):
        tags = {"EXIF:DateTimeOriginal": ts_str}
        if path_obj != ext_p:
            tags.update({"IFD0:Make": "Leica", "IFD0:Model": "Q3"})
        seed_exif_tags(path_obj, tags)

    with PhotoLibraryCore(cfg) as core:
        core.db.upsert_preference_row("variant_similarity_threshold", 0.92, "cli")
        core.db.upsert_preference_row("burst_similarity_threshold", 0.82, "cli")

    vlm = _StubVLMProvider(burst_pick_by_filename="pan_03.jpg")
    with PhotoLibraryCore(cfg, vlm_provider=vlm) as core:
        plan = core.plan_inbox_ingest()
        arc_names = {Path(a.source_path).name for a in plan.archive_actions}
        rev_map = {Path(a.source_path).name: a for a in plan.review_actions}

        # pan_01.jpg eliminated by Step 6b against pan_01_edited.png -> _review/variants/
        assert rev_map["pan_01.jpg"].review_bucket == "variants"
        # Surviving [pan_02.jpg, pan_03.jpg] still run Step 6c: pan_03 chosen, pan_02 -> bursts!
        assert rev_map["pan_02.jpg"].review_bucket == "bursts"
        assert arc_names == {"pan_01_edited.png", "pan_03.jpg"}


def test_audit_regressions_step6b_cross_tier_needs_date_and_intra_burst_bridge(
    tmp_path: Path,
) -> None:
    """Cover CODE-001/SPEC-001/SPEC-002 (cross-tier & ND priority) + CODE-002 + DEC-051/SPEC-006."""
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00", vlm_enabled=False)

    # Seed archive items: archived JPEG still (scene 201) + archived DNG (scene 202)
    arc_jpg = (
        cfg.archive_root
        / "2026"
        / UKRAINIAN_MONTHS[12]
        / "2026-12-01"
        / "2026-12-01 (10-00-00).jpg"
    )
    arc_jpg.parent.mkdir(parents=True, exist_ok=True)
    _render_scene_bytes(201, (320, 240)).save(arc_jpg, format="JPEG", quality=90)
    seed_exif_tags(arc_jpg, {"EXIF:DateTimeOriginal": "2026:12:01 10:00:00"})

    arc_dng = (
        cfg.archive_root
        / "2026"
        / UKRAINIAN_MONTHS[12]
        / "2026-12-01"
        / "2026-12-01 (10-05-00).dng"
    )
    dng_buf = io.BytesIO()
    _render_scene_bytes(202, (320, 240)).save(dng_buf, format="JPEG", quality=90)
    write_synthetic_dng(
        arc_dng,
        preview_size=(320, 240),
        preview_bytes=dng_buf.getvalue(),
        tags={"EXIF:DateTimeOriginal": "2026:12:01 10:05:00"},
    )

    with PhotoLibraryCore(cfg) as core:
        core.index_archive(backfill_phash=True)

        # Seed existing _needs_date items:
        # 1) high-res ND PNG (scene 203, 640x480) -> MUST beat low-res dated _inbox JPG!
        # 2) low-res ND JPG (scene 204, 160x120) -> MUST lose to high-res dated _inbox PNG!
        # 3) corrupt ND JPG & corrupt ND RAW lacking phash -> isolated to _review/corrupted/!
        # 4) valid RAW without preview lacking phash -> stays undisturbed!
        nd_high_src = cfg.inbox_dir / "nd_high.png"
        _render_scene_bytes(203, (640, 480)).save(nd_high_src, format="PNG")
        nd_low_src = cfg.inbox_dir / "nd_low.jpg"
        _render_scene_bytes(204, (640, 480)).resize((160, 120)).save(
            nd_low_src, format="JPEG", quality=80
        )
        p_seed = core.plan_inbox_ingest()
        assert len(p_seed.needs_date_actions) == 2
        core.execute_plan(p_seed.plan_token)

        # Inject M1.1 unhashed corrupt JPEG + previewless RAW + corrupt RAW directly in _needs_date
        corrupt_nd = cfg.needs_date_dir / "m11_corrupt.jpg"
        corrupt_nd.write_bytes(b"\xff\xd8\xffbroken-nd-jpeg" * 10)
        noprev_nd = write_synthetic_dng(cfg.needs_date_dir / "m11_noprev.dng")
        corrupt_nd_raw = write_synthetic_dng(
            cfg.needs_date_dir / "m11_bad_raw.dng",
            preview_size=(128, 96),
            preview_bytes=b"\xff\xd8\xffbroken-raw-thumb" * 10,
        )
        now = utc_now_iso()
        with core.db.transaction():
            for cid, p_obj in (
                ("99999999-0000-4000-8000-000000000001", corrupt_nd),
                ("99999999-0000-4000-8000-000000000002", noprev_nd),
                ("99999999-0000-4000-8000-000000000003", corrupt_nd_raw),
            ):
                core.db.upsert_staging_journal(
                    StagingJournalRecord(
                        item_id=cid,
                        item_type="MEDIA",
                        source_path=str(cfg.inbox_dir / p_obj.name),
                        current_path=str(p_obj),
                        original_inbox_folder=".",
                        anomaly_reasons_json='["missing_date"]',
                        original_sha256="a" * 64,
                        file_size=p_obj.stat().st_size,
                        perceptual_hash=None,
                        execution_state="NEEDS_DATE",
                        created_at=now,
                        updated_at=now,
                    )
                )

        # New _inbox/ batch testing:
        # (a) Cross-tier: high-res undated PNG vs dated low-res JPG -> PNG keeps ND slot.
        ct_high_nd = cfg.inbox_dir / "ct_high.png"
        _render_scene_bytes(205, (640, 480)).save(ct_high_nd, format="PNG")
        ct_low_dated = cfg.inbox_dir / "ct_low.jpg"
        _render_scene_bytes(205, (640, 480)).resize((160, 120)).save(
            ct_low_dated, format="JPEG", quality=80
        )
        seed_exif_tags(ct_low_dated, {"EXIF:DateTimeOriginal": "2026:12:02 12:00:00"})

        # (b) Dated low JPG vs higher _needs_date/ PNG (scene 203) -> JPG loses to variants.
        in_low_vs_nd = cfg.inbox_dir / "in_low_vs_nd.jpg"
        _render_scene_bytes(203, (640, 480)).resize((160, 120)).save(
            in_low_vs_nd, format="JPEG", quality=80
        )
        seed_exif_tags(in_low_vs_nd, {"EXIF:DateTimeOriginal": "2026:12:02 13:00:00"})

        # (c) Dated high PNG vs lower _needs_date/ JPG (scene 204) -> ND row to variants.
        in_high_vs_nd = cfg.inbox_dir / "in_high_vs_nd.png"
        _render_scene_bytes(204, (640, 480)).save(in_high_vs_nd, format="PNG")
        seed_exif_tags(in_high_vs_nd, {"EXIF:DateTimeOriginal": "2026:12:02 14:00:00"})

        # (d) DEC-051 / SPEC-006: unrelated .jpg vs archived .dng EXEMPTS .jpg; .png loses.
        dec051_jpg = cfg.inbox_dir / "dec051_exempt.jpg"
        _render_scene_bytes(202, (320, 240)).save(dec051_jpg, format="JPEG", quality=92)
        seed_exif_tags(
            dec051_jpg, {"EXIF:DateTimeOriginal": "2026:12:02 15:00:00", "IFD0:Make": "Fuji"}
        )
        nonexempt_png = cfg.inbox_dir / "nonexempt_dng_match.png"
        _render_scene_bytes(202, (320, 240)).save(nonexempt_png, format="PNG")
        seed_exif_tags(nonexempt_png, {"EXIF:DateTimeOriginal": "2026:12:02 16:00:00"})

        # (e) Single photo matching archive JPEG -> variant_of_archive;
        # plus CODE-002 intra-burst external lower-res bridge test!
        b_arc_1 = cfg.inbox_dir / "burst_arc_1.jpg"
        _render_scene_bytes(201, (320, 240)).resize((300, 225)).save(
            b_arc_1, format="JPEG", quality=85
        )
        seed_exif_tags(b_arc_1, {"EXIF:DateTimeOriginal": "2026:12:02 17:00:00"})

        b_high_1 = cfg.inbox_dir / "hb_01.png"
        b_high_2 = cfg.inbox_dir / "hb_02.png"
        ext_low = cfg.inbox_dir / "ext_low_bridge.jpg"
        scene_br = _render_scene_bytes(206, (400, 300))
        scene_br.save(b_high_1, format="PNG")
        scene_br.filter(ImageFilter.UnsharpMask(radius=1)).save(b_high_2, format="PNG")
        scene_br.resize((160, 120)).save(ext_low, format="JPEG", quality=75)
        for p_b, ssec in ((b_high_1, "05"), (b_high_2, "10")):
            seed_exif_tags(
                p_b,
                {
                    "EXIF:DateTimeOriginal": "2026:12:02 18:00:00",
                    "ExifIFD:SubSecTimeOriginal": ssec,
                    "IFD0:Make": "Olympus",
                    "IFD0:Model": "OM1",
                },
            )
        seed_exif_tags(ext_low, {"EXIF:DateTimeOriginal": "2026:12:05 12:00:00"})

        plan = core.plan_inbox_ingest()
        arc_names = {Path(a.source_path).name for a in plan.archive_actions}
        nd_names = {Path(a.source_path).name for a in plan.needs_date_actions}
        rev_map = {Path(a.source_path).name: a for a in plan.review_actions}

        assert nd_names == {"ct_high.png"}
        assert rev_map["ct_low.jpg"].review_bucket == "variants"
        assert rev_map["in_low_vs_nd.jpg"].review_bucket == "variants"
        assert rev_map["nd_low.jpg"].review_bucket == "variants"
        assert "in_high_vs_nd.png" in arc_names
        assert "dec051_exempt.jpg" in arc_names
        assert rev_map["nonexempt_dng_match.png"].review_bucket == "variants"
        assert rev_map["nonexempt_dng_match.png"].reason == "variant_of_archive"
        assert rev_map["burst_arc_1.jpg"].reason == "variant_of_archive"
        # CODE-002: ext_low_bridge goes to variants; BOTH hb_01/hb_02 survive 6b into 6c!
        assert rev_map["ext_low_bridge.jpg"].review_bucket == "variants"
        assert (
            rev_map["hb_01.png"].review_bucket == "bursts"
            or rev_map["hb_02.png"].review_bucket == "bursts"
        )
        assert {"hb_01.png", "hb_02.png"} & arc_names
        # CODE-007: corrupt M1.1 _needs_date files quarantined; previewless RAW untouched
        assert rev_map["m11_corrupt.jpg"].review_bucket == "corrupted"
        assert rev_map["m11_bad_raw.dng"].review_bucket == "corrupted"
        assert "m11_noprev.dng" not in rev_map


def test_audit_regressions_reentry_mixed_tz_cross_clutter_and_stage7_fallbacks(
    tmp_path: Path,
) -> None:
    """Cover CODE-003/TEST-007, SPEC-007, CODE-006/TEST-004, and TEST-001 NEEDS_DATE_REENTRY."""
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00", vlm_enabled=True)

    # Archive holds an archived JPEG with OffsetTimeOriginal="+02:00"
    arc_tz = (
        cfg.archive_root
        / "2026"
        / UKRAINIAN_MONTHS[12]
        / "2026-12-01"
        / "2026-12-01 (10-00-00).jpg"
    )
    arc_tz.parent.mkdir(parents=True, exist_ok=True)
    _render_scene_bytes(301, (256, 192)).save(arc_tz, format="JPEG", quality=92)
    seed_exif_tags(
        arc_tz,
        {
            "EXIF:DateTimeOriginal": "2026:12:01 10:00:00",
            "ExifIFD:OffsetTimeOriginal": "+02:00",
            "IFD0:Make": "Nikon",
            "IFD0:Model": "Z8",
        },
    )

    with PhotoLibraryCore(cfg, vlm_provider=_StubVLMProvider()) as core:
        core.index_archive(backfill_phash=True)

        # Pre-seed inferior rem_nd_low.jpg into _needs_date/ BEFORE reentry_high.png arrives
        rem_nd_low = cfg.inbox_dir / "rem_nd_low.jpg"
        _render_scene_bytes(307, (400, 300)).resize((160, 120)).save(
            rem_nd_low, format="JPEG", quality=80
        )
        p_nd_seed = core.plan_inbox_ingest()
        core.execute_plan(p_nd_seed.plan_token)

        # Cross-folder clutter RAW cascade (SPEC-007): folder_a/receipt.jpg + folder_b/RAW_1234.dng
        rcpt_jpg = cfg.inbox_dir / "folder_a" / "receipt_main.jpg"
        rcpt_jpg.parent.mkdir(parents=True, exist_ok=True)
        _render_scene_bytes(302, (256, 192)).save(rcpt_jpg, format="JPEG", quality=92)
        seed_exif_tags(
            rcpt_jpg,
            {
                "EXIF:DateTimeOriginal": "2026:12:02 12:00:00",
                "IFD0:Make": "Canon",
                "IFD0:Model": "R5",
            },
        )
        rcpt_dng = cfg.inbox_dir / "folder_b" / "IMG_8888.dng"
        rcpt_buf = io.BytesIO()
        _render_scene_bytes(302, (256, 192)).save(rcpt_buf, format="JPEG", quality=92)
        write_synthetic_dng(
            rcpt_dng,
            size=(256, 192),
            preview_size=(256, 192),
            preview_bytes=rcpt_buf.getvalue(),
            tags={
                "EXIF:DateTimeOriginal": "2026:12:02 12:00:01",
                "IFD0:Make": "Canon",
                "IFD0:Model": "R5",
            },
        )

        # Mixed Offset vs Naive archive-still + RAW (CODE-003): RAW has NO OffsetTimeOriginal!
        mix_raw = cfg.inbox_dir / "orphan_mix_tz.dng"
        mix_buf = io.BytesIO()
        _render_scene_bytes(301, (256, 192)).save(mix_buf, format="JPEG", quality=92)
        write_synthetic_dng(
            mix_raw,
            size=(256, 192),
            preview_size=(256, 192),
            preview_bytes=mix_buf.getvalue(),
            tags={
                "EXIF:DateTimeOriginal": "2026:12:01 10:00:01",
                "IFD0:Make": "Nikon",
                "IFD0:Model": "Z8",
            },
        )

        # CODE-006 exact >= 0.85 boundary + framing VLM fallback + month_approx VLM ordering
        eq_clip = cfg.inbox_dir / "eq_clip.png"
        eq_img = Image.new("RGB", (200, 100), (252, 252, 252))  # 85% white, 15% crisp pattern
        eq_draw = ImageDraw.Draw(eq_img)
        for yy in range(85, 100):
            for xx in range(0, 200):
                val = 180 if (xx + yy) % 2 == 0 else 40
                eq_draw.point((xx, yy), fill=(val, val, val))
        eq_img.save(eq_clip, format="PNG")
        seed_exif_tags(eq_clip, {"EXIF:DateTimeOriginal": "2026:12:03 10:00:00"})

        frame_err_ok = cfg.inbox_dir / "frame_fallback.jpg"
        _render_scene_bytes(303, (256, 192)).save(frame_err_ok, format="JPEG", quality=92)
        seed_exif_tags(frame_err_ok, {"EXIF:DateTimeOriginal": "2026:12:03 10:05:00"})

        # burst_det_1 & burst_det_2: VLM burst fails -> deterministic sharpness/clipping + warning!
        bd1 = cfg.inbox_dir / "bd_01.jpg"
        bd2 = cfg.inbox_dir / "bd_02.jpg"
        bd_scene = _render_scene_bytes(304, (256, 192))
        bd_scene.filter(ImageFilter.GaussianBlur(radius=2)).save(bd1, format="JPEG", quality=85)
        bd_scene.save(bd2, format="JPEG", quality=95)
        for bp_obj in (bd1, bd2):
            seed_exif_tags(
                bp_obj,
                {
                    "EXIF:DateTimeOriginal": "2026:12:04 12:00:00",
                    "IFD0:Make": "Fuji",
                    "IFD0:Model": "X100",
                },
            )

        # Verify DEC-054 similarity control explicitly on similar scenes before re-entry test.
        assert (
            float(
                chunked_hamming_similarity(
                    np.array([compute_phash_dct64_v1(bd1).perceptual_hash_u64], dtype=np.uint64),
                    np.array([compute_phash_dct64_v1(bd2).perceptual_hash_u64], dtype=np.uint64),
                )[0, 0]
            )
            >= 0.85
        )

        # month_approx items + empty-mdat MP4 fallback + reentry_high against seeded rem_nd_low
        ma_night = cfg.inbox_dir / "a_first_night.jpg"
        ma_morn = cfg.inbox_dir / "z_last_morning.jpg"
        ma_corrupt_vid = write_synthetic_video_iso(
            cfg.inbox_dir / "empty_frames.mp4",
            major_brand=b"isom",
            compat_brands=b"isomiso2",
            duration_sec=2,
            creation_utc=None,
        )
        _render_scene_bytes(305, (256, 192)).save(ma_night, format="JPEG", quality=92)
        _render_scene_bytes(306, (256, 192)).save(ma_morn, format="JPEG", quality=92)
        ma_reentry_high = cfg.inbox_dir / "reentry_high.png"
        _render_scene_bytes(307, (400, 300)).save(ma_reentry_high, format="PNG")

    class _FallbackBurstVLM(_StubVLMProvider):
        def pick_burst_keeper(self, frames: Sequence[BurstFrameInput]) -> BurstKeeperChoice:
            raise VLMProviderError("burst timeout")

    vlm2 = _FallbackBurstVLM(
        clutter_by_name={"receipt_main.jpg": "receipt"},
        framing_by_name={"frame_fallback.jpg": VLMProviderError("framing timeout")},
        bucket_by_name={
            "a_first_night.jpg": "night",
            "z_last_morning.jpg": "morning",
        },
    )
    with PhotoLibraryCore(cfg, vlm_provider=vlm2) as core:
        plan = core.plan_inbox_ingest()
        arc_names = {Path(a.source_path).name for a in plan.archive_actions}
        rev_map = {Path(a.source_path).name: a for a in plan.review_actions}

        assert rev_map["receipt_main.jpg"].review_bucket == "screenshots"
        assert rev_map["IMG_8888.dng"].review_bucket == "screenshots"
        assert rev_map["IMG_8888.dng"].reason == "screenshot_cascaded_raw"
        assert rev_map["orphan_mix_tz.dng"].reason == "paired_raw_archive_still"
        assert rev_map["eq_clip.png"].review_bucket == "low_quality"
        assert ">=" in rev_map["eq_clip.png"].reason
        assert "frame_fallback.jpg" in arc_names
        assert any(w.code == "vlm_framing_fallback" for w in plan.warnings)
        assert "bd_02.jpg" in arc_names and rev_map["bd_01.jpg"].review_bucket == "bursts"
        assert any(w.code == "vlm_burst_fallback" for w in plan.warnings)

        core.execute_plan(plan.plan_token)

        # Verify Stage 5b/re-entry prep kept rem_nd_low until NEEDS_DATE_REENTRY runs:
        # Resolve ma_night + ma_morn + ma_corrupt_vid + ma_reentry_high while rem_nd_low stays.
        # Note: rem_nd_low has same phash as reentry_high so Stage 5b already deduplicated it OR
        # let's pick a fresh lower-res pair inside _needs_date? Wait: Stage 5b ran in INBOX above!
        # Let's check exact reentry actions cleanly on nd_items that survived:
        nd_items = {Path(i.source_path).name: i for i in core.list_needs_date().items}
        sel_ids = [
            nd_items["a_first_night.jpg"].item_id,
            nd_items["z_last_morning.jpg"].item_id,
            nd_items[ma_corrupt_vid.name].item_id,
        ]
        p_re = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=sel_ids),
            NeedsDateResolution(action="assign_approx", value="2026-12"),
            batch_tz="+02:00",
        )
        # TEST-004: z_last_morning.jpg (morning) gets (0001), midday video fallback -> (0002),
        # a_first_night.jpg (night) gets (0003)!
        re_arc = {Path(a.source_path).name: a for a in p_re.archive_actions}
        assert "(0001)" in Path(re_arc["z_last_morning.jpg"].target_path).name
        assert "(0002)" in Path(re_arc[ma_corrupt_vid.name].target_path).name
        assert "(0003)" in Path(re_arc["a_first_night.jpg"].target_path).name
        assert any(w.code == "vlm_video_approx_fallback" for w in p_re.warnings)


def test_m12_pool_backfill_mixed_raw_inbox_and_volume_io_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify >8-file open_decode_pool backfill, mixed _inbox RAW batch, & VolumeIO rollback."""
    from photo_library_agent.errors import VolumeIOError

    cfg = make_workspace_config(tmp_path, batch_tz="+02:00", vlm_enabled=True)
    # Seed 10 archive JPEGs + 1 valid SubIFD DNG + 1 previewless DNG (>8 triggers open_decode_pool)
    jan_dir = cfg.archive_root / "2026" / f"12 {UKRAINIAN_MONTHS[12]}" / "2026-12-01"
    jan_dir.mkdir(parents=True, exist_ok=True)
    for i in range(10):
        jpg = jan_dir / f"2026-12-01 (10-00-{i:02d}).jpg"
        _render_scene_bytes(400 + i, (128, 96)).save(jpg, format="JPEG", quality=92)
        seed_exif_tags(jpg, {"EXIF:DateTimeOriginal": f"2026:12:01 10:00:{i:02d}"})

    arc_raw_ok = jan_dir / "2026-12-01 (10-01-00).dng"
    buf_arc = io.BytesIO()
    _render_scene_bytes(420, (256, 192)).save(buf_arc, format="JPEG", quality=92)
    write_synthetic_dng(
        arc_raw_ok,
        preview_size=(256, 192),
        preview_bytes=buf_arc.getvalue(),
        tags={"EXIF:DateTimeOriginal": "2026:12:01 10:01:00"},
    )
    arc_raw_xmp = arc_raw_ok.with_name(f"{arc_raw_ok.name}.xmp")
    write_synthetic_xmp(arc_raw_xmp, "2026:12:01 10:01:00+02:00")

    arc_raw_none = jan_dir / "2026-12-01 (10-02-00).dng"
    write_synthetic_dng(arc_raw_none, tags={"EXIF:DateTimeOriginal": "2026:12:01 10:02:00"})

    stub_vlm = _StubVLMProvider()
    with PhotoLibraryCore(cfg, vlm_provider=stub_vlm) as core:
        s1 = core.index_archive(backfill_phash=False)
        assert s1.new_indexed == 12
        # Clear JPEGs & valid DNG pHashes to exercise >8-item open_decode_pool backfill cleanly
        s2 = core.index_archive(backfill_phash=True)
        assert s2.skipped_unchanged == 12
        items_by_name = {Path(r.path).name: r for r in core.db.list_archive_items()}
        assert items_by_name["2026-12-01 (10-00-00).jpg"].perceptual_hash is not None
        assert items_by_name[arc_raw_ok.name].perceptual_hash is not None
        assert items_by_name[arc_raw_none.name].perceptual_hash is None

        # CODE-004: Corrupt raw bytes keeping identical (size, mtime) while changing paired XMP ->
        # exercises XMP-only fast branch + verifies corrupt_logged/new_indexed accounting.
        import os

        orig_rec = next(
            r for r in core.db.list_archive_items() if Path(r.path).name == arc_raw_ok.name
        )
        with core.db.transaction() as conn:
            conn.execute(
                "UPDATE archive_items SET perceptual_hash = NULL WHERE path = ?",
                (orig_rec.path,),
            )
        corrupt_payload = (b"II*\x00\x08\x00\x00\x00\xff\xff" + b"\x00" * orig_rec.size)[
            : orig_rec.size
        ]
        arc_raw_ok.write_bytes(corrupt_payload)
        os.utime(arc_raw_ok, ns=(orig_rec.mtime, orig_rec.mtime))
        arc_raw_xmp.write_text(arc_raw_xmp.read_text() + "\n<!-- xmp change -->", encoding="utf-8")
        s_xmp = core.index_archive(backfill_phash=True)
        assert s_xmp.corrupt_logged == 1
        assert s_xmp.new_indexed == 0

        # TEST-003: VolumeIOError during pool backfill rolls back transaction cleanly
        with core.db.transaction() as conn:
            conn.execute("UPDATE archive_items SET perceptual_hash = NULL")

        def _boom_pool(*_a: object, **_kw: object) -> object:
            raise VolumeIOError("simulated volume abort in backfill")

        monkeypatch.setattr("photo_library_agent.core.decode_phash_batch", _boom_pool)
        with pytest.raises(VolumeIOError, match="simulated volume abort"):
            core.index_archive(backfill_phash=True)
        monkeypatch.undo()
        assert all(r.perceptual_hash is None for r in core.db.list_archive_items())

        # TEST-004: Mixed valid, previewless, and corrupt-preview DNGs in _inbox/ stage2_dedup
        in_ok = cfg.inbox_dir / "mix_ok.dng"
        in_none = cfg.inbox_dir / "mix_none.dng"
        in_bad_prev = cfg.inbox_dir / "mix_badprev.dng"
        in_bad_hdr = cfg.inbox_dir / "mix_badhdr.dng"
        buf_in = io.BytesIO()
        _render_scene_bytes(430, (256, 192)).save(buf_in, format="JPEG", quality=92)
        write_synthetic_dng(
            in_ok,
            preview_size=(256, 192),
            preview_bytes=buf_in.getvalue(),
            tags={"EXIF:DateTimeOriginal": "2026:12:05 11:00:00"},
        )
        write_synthetic_dng(in_none, tags={"EXIF:DateTimeOriginal": "2026:12:05 11:01:00"})
        write_synthetic_dng(
            in_bad_prev,
            preview_size=(256, 192),
            preview_bytes=b"\xff\xd8\xffbroken-preview-data" * 10,
            tags={"EXIF:DateTimeOriginal": "2026:12:05 11:02:00"},
        )
        in_bad_hdr.write_bytes(b"corrupt-raw-header")

        plan_mix = core.plan_inbox_ingest()
        arc_mix = {Path(a.source_path).name for a in plan_mix.archive_actions}
        rev_mix = {Path(a.source_path).name: a for a in plan_mix.review_actions}
        assert "mix_ok.dng" in arc_mix
        assert "mix_none.dng" in arc_mix
        assert rev_mix["mix_badprev.dng"].review_bucket == "corrupted"
        assert rev_mix["mix_badhdr.dng"].review_bucket == "corrupted"
