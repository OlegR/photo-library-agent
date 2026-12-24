"""Stage 2 & Stage 5a Exact/Pixel Deduplication and MediaDecoder tests (EVALS §2.1)."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from photo_library_agent.core import PhotoLibraryCore
from photo_library_agent.tools.media_decoder import (
    CorruptedImageError,
    DecodedImageInfo,
    compute_pixel_hash_and_dims,
    decode_pixel_hashes_batch,
)
from tests.fixtures.synthetic import (
    make_workspace_config,
    seed_exif_tags,
    write_synthetic_dng,
    write_synthetic_png,
    write_synthetic_tiff,
    write_synthetic_xmp,
)


def test_pixel_hash_v1_exif_transpose_rgba_black_and_aspect_isolation(tmp_path: Path) -> None:
    # Vertical image rotated 90 deg via EXIF Orientation vs already-upright PNG
    upright = tmp_path / "upright.png"
    img_upright = Image.new("RGB", (4, 6), (10, 20, 30))
    img_upright.putpixel((0, 0), (255, 0, 0))
    img_upright.save(upright, format="PNG")

    rotated = tmp_path / "rotated.png"
    # Rotate 90 CW (so pixel (0,0) ends up at (5,0) in un-transposed 6x4 storage)
    img_upright.rotate(-90, expand=True).save(rotated, format="PNG")
    # Tag Orientation=8 (Rotate 270 CW / 90 CCW on read to restore upright!)
    seed_exif_tags(rotated, {"IFD0:Orientation": "8"})

    h_upright = compute_pixel_hash_and_dims(upright)
    h_rotated = compute_pixel_hash_and_dims(rotated)
    assert h_upright.width == 4 and h_upright.height == 6
    assert h_rotated.width == 4 and h_rotated.height == 6
    assert h_upright.pixel_hash == h_rotated.pixel_hash

    # RGBA transparent compositing over #000000 matches solid RGB black
    rgba_p = write_synthetic_png(
        tmp_path / "trans.png", size=(6, 4), color=(255, 100, 50, 0), mode="RGBA"
    )
    solid_black = write_synthetic_png(tmp_path / "black.png", size=(6, 4), color=(0, 0, 0))
    assert (
        compute_pixel_hash_and_dims(rgba_p).pixel_hash
        == compute_pixel_hash_and_dims(solid_black).pixel_hash
    )

    # Different aspect ratio (6x4 vs 4x6) with identical solid flat byte count must NOT collide
    solid_black_tall = write_synthetic_png(
        tmp_path / "black_tall.png", size=(4, 6), color=(0, 0, 0)
    )
    assert (
        compute_pixel_hash_and_dims(solid_black).pixel_hash
        != compute_pixel_hash_and_dims(solid_black_tall).pixel_hash
    )


def test_dedup_archive_richer_exif_and_batch_winner_and_corrupt_bomb(
    tmp_path: Path, monkeypatch: object
) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    # 1. Existing archive photo with low EXIF score
    arc_img = cfg.archive_root / "2026" / "12 Грудень" / "2026-12-01" / "2026-12-01 (19-02-11).png"
    write_synthetic_png(
        arc_img,
        size=(8, 8),
        color=(33, 66, 99),
        tags={"EXIF:DateTimeOriginal": "2026:12:01 19:02:11"},
    )

    with PhotoLibraryCore(cfg) as core:
        stats = core.index_archive()
        assert stats.new_indexed == 1

        # Incoming pixel_exact match with higher EXIF score -> duplicates, archive untouched
        in_dup_arc = cfg.inbox_dir / "rich_copy.tiff"
        write_synthetic_tiff(
            in_dup_arc,
            size=(8, 8),
            color=(33, 66, 99),
            tags={
                "EXIF:DateTimeOriginal": "2026:12:01 19:02:11",
                "IFD0:Make": "Nikon",
                "IFD0:Model": "Z6",
            },
        )
        in_dup_xmp = write_synthetic_xmp(cfg.inbox_dir / "rich_copy.tiff.xmp")

        # Incoming batch pixel_exact pair: higher EXIF score wins over lower score
        b_poor = write_synthetic_png(
            cfg.inbox_dir / "a_poor.png",
            size=(6, 6),
            color=(1, 2, 3),
            tags={"EXIF:DateTimeOriginal": "2026:12:02 10:00:00"},
        )
        b_rich = write_synthetic_png(
            cfg.inbox_dir / "z_rich.png",
            size=(6, 6),
            color=(1, 2, 3),
            tags={
                "EXIF:DateTimeOriginal": "2026:12:02 10:00:00",
                "IFD0:Make": "Canon",
                "IFD0:Model": "R5",
            },
        )

        # Standalone RAW skips pixel_hash
        raw_dng = write_synthetic_dng(
            cfg.inbox_dir / "raw_only.dng",
            size=(6, 6),
            tags={"EXIF:DateTimeOriginal": "2026:12:03 11:00:00", "IFD0:Make": "Leica"},
        )

        # Decompression bomb (> 2x MAX_IMAGE_PIXELS) -> isolates safely to _review/corrupted/
        bomb = write_synthetic_png(
            cfg.inbox_dir / "bomb.png",
            size=(20, 20),
            color=(4, 5, 6),
            tags={"EXIF:DateTimeOriginal": "2026:12:04 12:00:00"},
        )
        import PIL.Image as PilImage

        monkeypatch.setattr(PilImage, "MAX_IMAGE_PIXELS", 150)  # type: ignore[attr-defined]

        plan = core.plan_inbox_ingest()
        monkeypatch.setattr(PilImage, "MAX_IMAGE_PIXELS", 100_000_000)  # type: ignore[attr-defined]

        arc_targets = {Path(a.current_path).name: a for a in plan.archive_actions}
        rev_targets = {Path(a.current_path).name: a for a in plan.review_actions}

        assert in_dup_arc.name in rev_targets
        assert rev_targets[in_dup_arc.name].review_bucket == "duplicates"
        assert rev_targets[in_dup_arc.name].richer_exif_for_phase2 is True
        assert rev_targets[in_dup_arc.name].xmp_source_path == str(in_dup_xmp)

        assert b_rich.name in arc_targets
        assert b_poor.name in rev_targets
        assert rev_targets[b_poor.name].review_bucket == "duplicates"

        assert raw_dng.name in arc_targets
        assert arc_targets[raw_dng.name].pixel_hash is None

        assert bomb.name in rev_targets
        assert rev_targets[bomb.name].review_bucket == "corrupted"

        res = core.execute_plan(plan.plan_token)
        assert res.status == "SUCCEEDED"
        assert res.archived_count == 2
        assert res.quarantined_count == 3
        assert arc_img.exists()


def test_stage5a_dec034_needs_date_supersede_and_preservation(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    with PhotoLibraryCore(cfg) as core:
        # Phase 1: Put two undated photos into _needs_date/
        nd_pixel_win = write_synthetic_png(
            cfg.inbox_dir / "scan_A.png", size=(14, 14), color=(50, 60, 70)
        )
        nd_keep = write_synthetic_png(
            cfg.inbox_dir / "scan_B.png", size=(16, 16), color=(80, 90, 100)
        )
        p1 = core.plan_inbox_ingest()
        assert len(p1.needs_date_actions) == 2
        r1 = core.execute_plan(p1.plan_token)
        assert r1.needs_date_count == 2
        assert (cfg.needs_date_dir / nd_pixel_win.name).exists()
        assert (cfg.needs_date_dir / nd_keep.name).exists()

        # Phase 2: Clean dated duplicate for scan_A -> wins over _needs_date/ scan_A!
        # Tier-1 dated duplicate for scan_B -> existing stays; incoming goes duplicates!
        clean_new = write_synthetic_png(
            cfg.inbox_dir / "dated_A.png",
            size=(14, 14),
            color=(50, 60, 70),
            tags={"EXIF:DateTimeOriginal": "2026:12:05 15:00:00"},
        )
        tier1_new = write_synthetic_png(
            cfg.inbox_dir / "bad_date_B.png",
            size=(16, 16),
            color=(80, 90, 100),
            tags={"EXIF:DateTimeOriginal": "1970:01:01 00:00:00"},
        )

        p2 = core.plan_inbox_ingest()
        assert any(Path(a.current_path).name == clean_new.name for a in p2.archive_actions)
        rev_names = {Path(a.current_path).name: a for a in p2.review_actions}
        assert "scan_A.png" in rev_names
        assert rev_names["scan_A.png"].review_bucket == "duplicates"
        assert tier1_new.name in rev_names
        assert rev_names[tier1_new.name].review_bucket == "duplicates"

        r2 = core.execute_plan(p2.plan_token)
        assert r2.status == "SUCCEEDED"
        assert (
            cfg.archive_root / "2026" / "12 Грудень" / "2026-12-05" / "2026-12-05 (15-00-00).png"
        ).exists()
        assert (cfg.review_bucket_dir("duplicates") / "scan_A.png").exists()
        assert (cfg.review_bucket_dir("duplicates") / "bad_date_B.png").exists()
        assert (cfg.needs_date_dir / "scan_B.png").exists()
        assert not (cfg.needs_date_dir / "scan_A.png").exists()


def test_sec001_warning_zone_bomb_and_parallel_pixel_hash_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import PIL.Image as PilImage

    # 20x20=400 px with MAX_IMAGE_PIXELS=250 falls in (MAX, 2*MAX], where Pillow emits warning!
    warn_img = write_synthetic_png(tmp_path / "warn_bomb.png", size=(20, 20), color=(9, 8, 7))
    monkeypatch.setattr(PilImage, "MAX_IMAGE_PIXELS", 250)
    with pytest.raises(CorruptedImageError, match=r"exceeds limit|MAX_IMAGE_PIXELS"):
        compute_pixel_hash_and_dims(warn_img)
    monkeypatch.undo()

    # Verify Stage 2 quarantines warning-zone bomb as corrupted without full pixel decode
    cfg = make_workspace_config(tmp_path)
    write_synthetic_png(
        cfg.inbox_dir / "stage2_warn_bomb.png",
        size=(20, 20),
        color=(9, 8, 7),
        tags={"EXIF:DateTimeOriginal": "2026:12:06 10:00:00"},
    )
    with PhotoLibraryCore(cfg) as core:
        monkeypatch.setattr(PilImage, "MAX_IMAGE_PIXELS", 250)
        plan = core.plan_inbox_ingest()
        monkeypatch.undo()
        assert len(plan.review_actions) == 1
        assert plan.review_actions[0].review_bucket == "corrupted"

    # Exercise ProcessPoolExecutor batch path (> 8 unique files) with valid + 1 corrupt file
    batch_dir = tmp_path / "pool_batch"
    valid_paths = [
        write_synthetic_png(batch_dir / f"img_{i:02d}.png", size=(8, 8), color=(i * 15, 20, 30))
        for i in range(10)
    ]
    bad_path = batch_dir / "corrupt.png"
    bad_path.write_bytes(b"not-a-png")
    res_map = decode_pixel_hashes_batch([*valid_paths, bad_path])
    assert all(isinstance(res_map[p], DecodedImageInfo) for p in valid_paths)
    assert isinstance(res_map[bad_path], CorruptedImageError)
