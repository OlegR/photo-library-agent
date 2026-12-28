"""Stage 3 M1.1 Screenshots + Companion Cascade and Stage 4 Companions / DEC-045 tests."""

from __future__ import annotations

from pathlib import Path

from photo_library_agent.contracts import NeedsDateFilter, NeedsDateResolution
from photo_library_agent.core import PhotoLibraryCore
from tests.fixtures.synthetic import (
    make_workspace_config,
    write_synthetic_dng,
    write_synthetic_heic,
    write_synthetic_jpeg,
    write_synthetic_png,
    write_synthetic_video_iso,
    write_synthetic_xmp,
)


def test_m11_screenshots_dims_tags_prefixes_and_companion_cascade(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    # 1. Pre-seed Live .mov in _needs_date/ sharing ContentIdentifier with incoming screenshot
    with PhotoLibraryCore(cfg) as core:
        nd_mov = write_synthetic_video_iso(
            cfg.inbox_dir / "IMG_0010.MOV",
            duration_sec=2,
            creation_utc=None,
            tags={"Keys:ContentIdentifier": "CID-SCREEN-CASCADE"},
        )
        p_nd = core.plan_inbox_ingest()
        assert len(p_nd.needs_date_actions) == 1
        core.execute_plan(p_nd.plan_token)
        assert (cfg.needs_date_dir / "IMG_0010.mov").exists()

        # 2. Screenshot triggers in _inbox/:
        # (a) ExifIFD:UserComment == Screenshot + paired CID in _needs_date/ & paired RAW
        s1 = write_synthetic_jpeg(
            cfg.inbox_dir / "shot_usercomment.jpg",
            size=(20, 20),
            color=(11, 22, 33),
            apple_content_id="CID-SCREEN-CASCADE",
            tags={
                "EXIF:DateTimeOriginal": "2026:12:01 10:00:00",
                "ExifIFD:UserComment": "Screenshot",
            },
        )
        # Paired RAW with screenshot filename -> cascades to _review/screenshots/ (NOT variants!)
        s1_raw = write_synthetic_dng(
            cfg.inbox_dir / "shot_usercomment.dng",
            size=(20, 20),
            tags={"EXIF:DateTimeOriginal": "2026:12:01 10:00:00"},
        )
        # (b) XMP:CreatorTool containing screencapture
        s2 = write_synthetic_png(
            cfg.inbox_dir / "capture.png",
            size=(10, 10),
            tags={
                "EXIF:DateTimeOriginal": "2026:12:01 10:01:00",
                "XMP-xmp:CreatorTool": "screencapture",
            },
        )
        # (c) Ukrainian localized prefix
        s3 = write_synthetic_jpeg(
            cfg.inbox_dir / "Знімок екрана 2026.jpg",
            size=(10, 10),
            tags={"EXIF:DateTimeOriginal": "2026:12:01 10:02:00"},
        )
        # (d) Non-camera .png matching portrait/landscape screen dims (2532x1170 rotated mobile)
        s4 = write_synthetic_png(
            cfg.inbox_dir / "ui_screen.png",
            size=(2532, 1170),
            tags={"EXIF:DateTimeOriginal": "2026:12:01 10:03:00"},
        )
        # Counter-examples that must NOT quarantine as screenshots:
        # - Untagged .jpg with 1080x1920 dims (messenger export)
        clean_jpg = write_synthetic_jpeg(
            cfg.inbox_dir / "messenger.jpg",
            size=(1080, 1920),
            tags={"EXIF:DateTimeOriginal": "2026:12:01 10:04:00"},
        )
        # - Camera .png WITH Make/Model at 1080x1920
        cam_png = write_synthetic_png(
            cfg.inbox_dir / "camera_1080.png",
            size=(1080, 1920),
            tags={
                "EXIF:DateTimeOriginal": "2026:12:01 10:05:00",
                "IFD0:Make": "Sony",
                "IFD0:Model": "A7",
            },
        )
        # - Apple ProRAW camera JPEG with ImageCaptureType == 1 must archive (GitHub #12)
        proraw_jpg = write_synthetic_jpeg(
            cfg.inbox_dir / "proraw_photo.jpg",
            size=(24, 16),
            apple_capture_type=1,
            tags={
                "EXIF:DateTimeOriginal": "2026:12:01 10:06:00",
                "IFD0:Make": "Apple",
                "IFD0:Model": "iPhone 17 Pro Max",
            },
        )

        plan = core.plan_inbox_ingest()
        rev_map = {Path(a.source_path).name: a for a in plan.review_actions}
        arc_names = {Path(a.current_path).name for a in plan.archive_actions}

        for name in (s1.name, s1_raw.name, nd_mov.name, s2.name, s3.name, s4.name):
            assert name in rev_map, f"Expected {name} in review_actions"
            assert rev_map[name].review_bucket == "screenshots"

        assert clean_jpg.name in arc_names
        assert cam_png.name in arc_names
        assert proraw_jpg.name in arc_names

        res = core.execute_plan(plan.plan_token)
        assert res.status == "SUCCEEDED"
        assert (cfg.review_bucket_dir("screenshots") / "IMG_0010.mov").exists()
        assert (cfg.review_bucket_dir("screenshots") / s1_raw.name).exists()


def test_stage4_live_mov_raw_pairs_dec045_conflicts_and_dec035(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    # 1. Pre-seed archived RAW inside <ARCHIVE_ROOT> for DEC-035 test
    arc_raw = cfg.archive_root / "2026" / "12 Грудень" / "2026-12-01" / "2026-12-01 (12-00-00).dng"
    write_synthetic_dng(
        arc_raw,
        size=(20, 15),
        tags={
            "EXIF:DateTimeOriginal": "2026:12:01 12:00:00",
            "IFD0:Make": "Canon",
            "IFD0:Model": "R6",
        },
    )

    with PhotoLibraryCore(cfg) as core:
        core.index_archive()

        # 2. DEC-035 incoming JPEG matching archived RAW -> archives normally
        inc_jpg_arc_raw = write_synthetic_jpeg(
            cfg.inbox_dir / "from_arc_raw.jpg",
            size=(20, 15),
            tags={
                "EXIF:DateTimeOriginal": "2026:12:01 12:00:00",
                "IFD0:Make": "Canon",
                "IFD0:Model": "R6",
            },
        )

        # 3. Live Photo pair: HEIC + .mov <= 5s with matching ContentIdentifier; >5s .mov kept!
        live_still = write_synthetic_heic(
            cfg.inbox_dir / "trip" / "IMG_1001.HEIC",
            size=(16, 12),
            color=(200, 100, 50),
            apple_content_id="CID-LIVE-1",
            tags={"EXIF:DateTimeOriginal": "2026:12:02 14:00:00"},
        )
        live_mov = write_synthetic_video_iso(
            cfg.inbox_dir / "trip" / "IMG_1001.MOV",
            duration_sec=3,
            tags={
                "Keys:CreationDate": "2026:12:02 14:00:00+02:00",
                "Keys:ContentIdentifier": "CID-LIVE-1",
            },
        )
        long_mov = write_synthetic_video_iso(
            cfg.inbox_dir / "trip" / "IMG_1002.MOV",
            duration_sec=8,
            tags={
                "Keys:CreationDate": "2026:12:02 14:05:00+02:00",
                "Keys:ContentIdentifier": "CID-LIVE-1",
            },
        )

        # 4. ProRAW DNG + HEIC DEC-045 valid date inheritance (undated HEIC inherits valid RAW date)
        proraw_heic = write_synthetic_heic(
            cfg.inbox_dir / "trip" / "IMG_2001.HEIC", size=(20, 15), color=(30, 180, 90)
        )
        proraw_dng = write_synthetic_dng(
            cfg.inbox_dir / "trip" / "IMG_2001.DNG",
            size=(20, 15),
            tags={
                "EXIF:DateTimeOriginal": "2026:12:03 09:30:00",
                "IFD0:Make": "Apple",
                "IFD0:Model": "iPhone",
            },
        )
        proraw_dng_xmp = write_synthetic_xmp(cfg.inbox_dir / "trip" / "IMG_2001.DNG.xmp")

        # 5. Tier-1 1970 RAW must NOT grant DEC-045 inheritance onto undated JPG
        bad_raw_jpg = write_synthetic_jpeg(
            cfg.inbox_dir / "bad_raw" / "IMG_3001.jpg", size=(24, 15), color=(150, 40, 190)
        )
        bad_raw_dng = write_synthetic_dng(
            cfg.inbox_dir / "bad_raw" / "IMG_3001.dng",
            size=(24, 15),
            tags={"EXIF:DateTimeOriginal": "1970:01:01 00:00:00"},
        )

        # 6. Cross-folder & Make conflict & Aspect ratio conflict pairs MUST NOT pair
        cf_jpg = write_synthetic_jpeg(
            cfg.inbox_dir / "dir_a" / "IMG_4001.jpg",
            size=(18, 12),
            color=(10, 20, 30),
            tags={"EXIF:DateTimeOriginal": "2026:12:04 10:00:00"},
        )
        cf_dng = write_synthetic_dng(
            cfg.inbox_dir / "dir_b" / "IMG_4001.dng",
            size=(18, 12),
            tags={"EXIF:DateTimeOriginal": "2026:12:04 10:00:00"},
        )
        mk_jpg = write_synthetic_jpeg(
            cfg.inbox_dir / "conflict" / "IMG_5001.jpg",
            size=(22, 12),
            color=(40, 50, 60),
            tags={"EXIF:DateTimeOriginal": "2026:12:04 11:00:00", "IFD0:Make": "Canon"},
        )
        mk_dng = write_synthetic_dng(
            cfg.inbox_dir / "conflict" / "IMG_5001.dng",
            size=(22, 12),
            tags={"EXIF:DateTimeOriginal": "2026:12:04 11:00:00", "IFD0:Make": "Nikon"},
        )
        ar_jpg = write_synthetic_jpeg(
            cfg.inbox_dir / "conflict" / "IMG_6001.jpg",
            size=(14, 12),
            color=(70, 80, 90),
            tags={"EXIF:DateTimeOriginal": "2026:12:04 12:00:00"},
        )
        ar_dng = write_synthetic_dng(
            cfg.inbox_dir / "conflict" / "IMG_6001.dng",
            size=(24, 12),
            tags={"EXIF:DateTimeOriginal": "2026:12:04 12:00:00"},
        )

        plan = core.plan_inbox_ingest()
        arc_map = {Path(a.current_path).name: a for a in plan.archive_actions}
        rev_map = {Path(a.current_path).name: a for a in plan.review_actions}
        nd_names = {Path(a.current_path).name for a in plan.needs_date_actions}

        assert inc_jpg_arc_raw.name in arc_map
        assert live_still.name in arc_map
        assert long_mov.name in arc_map
        assert live_mov.name in rev_map and rev_map[live_mov.name].review_bucket == "variants"

        # DEC-045 inherited RAW -> Staged Write HEIC + DNG (+ normalized xmp) to _review/variants/
        assert proraw_heic.name in arc_map
        assert arc_map[proraw_heic.name].date_source == "inherited_raw"
        assert arc_map[proraw_heic.name].requires_staged_write is True
        assert proraw_dng.name in rev_map and rev_map[proraw_dng.name].review_bucket == "variants"
        assert rev_map[proraw_dng.name].xmp_source_path == str(proraw_dng_xmp)

        # Tier-1 1970 RAW paired -> JPG stays missing_date -> _needs_date/
        assert bad_raw_jpg.name in nd_names
        assert bad_raw_dng.name in rev_map

        # Unpaired cross-folder / Make / Aspect ratio -> archive independently
        for standalone in (
            cf_jpg.name,
            cf_dng.name,
            mk_jpg.name,
            mk_dng.name,
            ar_jpg.name,
            ar_dng.name,
        ):
            assert standalone in arc_map

        res = core.execute_plan(plan.plan_token)
        assert res.status == "SUCCEEDED"
        # Verify inherited date was written into HEIC inside archive
        archived_heic = (
            cfg.archive_root / "2026" / "12 Грудень" / "2026-12-03" / "2026-12-03 (09-30-00).heic"
        )
        assert archived_heic.exists()
        tags_map, _ = core.exiftool.read_tags_batch([archived_heic])
        assert tags_map[archived_heic]["ExifIFD:DateTimeOriginal"] == "2026:12:03 09:30:00"


def test_companion_reentry_preserves_manual_date_dual_anchors_and_nd_raw_xmp(
    tmp_path: Path,
) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    with PhotoLibraryCore(cfg) as core:
        # 1. Seed dual screenshot cascade against _needs_date RAW (CODE-008.4):
        #    _needs_date/shot.dng Make=Canon -> IMG_9001.png (Make=Apple) conflicts,
        #    IMG_9001.jpg (Make=None) matches and cascades shot.dng to _review/screenshots/
        write_synthetic_dng(
            cfg.inbox_dir / "dup_anchor" / "IMG_9001.dng",
            size=(16, 12),
            tags={"IFD0:Make": "Canon"},
        )
        # Put shot_only RAW into _needs_date by separating it across two runs so it isn't paired yet
        p_seed = core.plan_inbox_ingest()
        core.execute_plan(p_seed.plan_token)

        write_synthetic_png(
            cfg.inbox_dir / "dup_anchor" / "IMG_9001.png",
            size=(1170, 2532),
            tags={"EXIF:DateTimeOriginal": "2026:12:05 10:00:00", "IFD0:Make": "Apple"},
        )
        write_synthetic_jpeg(
            cfg.inbox_dir / "dup_anchor" / "IMG_9001.jpg",
            size=(16, 12),
            tags={
                "EXIF:DateTimeOriginal": "2026:12:05 10:00:00",
                "ExifIFD:UserComment": "Screenshot",
            },
        )
        p_casc = core.plan_inbox_ingest()
        assert any(
            a.review_bucket == "screenshots" and Path(a.source_path).name == "IMG_9001.dng"
            for a in p_casc.review_actions
        )
        core.execute_plan(p_casc.plan_token)
        assert not (cfg.needs_date_dir / "IMG_9001.dng").exists()

        # 2. _needs_date/ RAW .xmp grants DEC-045 inheritance to incoming JPG (SPEC-007.1)
        for i in range(5):
            write_synthetic_jpeg(
                cfg.inbox_dir / "nd_xmp" / f"ref_{i}.jpg",
                size=(10 + i, 10),
                tags={"EXIF:DateTimeOriginal": f"2026:12:01 10:0{i}:00", "IFD0:Make": "Sony"},
            )
        write_synthetic_dng(cfg.inbox_dir / "nd_xmp" / "pair_xmp.dng", size=(16, 12))
        write_synthetic_xmp(
            cfg.inbox_dir / "nd_xmp" / "pair_xmp.dng.xmp",
            date_created="2024-01-01T10:00:00+02:00",
        )
        p_xmp_nd = core.plan_inbox_ingest()
        core.execute_plan(p_xmp_nd.plan_token)
        assert (cfg.needs_date_dir / "pair_xmp.dng").exists()
        assert (cfg.needs_date_dir / "pair_xmp.dng.xmp").exists()

        write_synthetic_jpeg(cfg.inbox_dir / "nd_xmp" / "pair_xmp.jpg", size=(16, 12))
        p_inherit_nd = core.plan_inbox_ingest()
        arc_pair = {Path(a.source_path).name: a for a in p_inherit_nd.archive_actions}
        assert "pair_xmp.jpg" in arc_pair
        assert arc_pair["pair_xmp.jpg"].date_source == "inherited_raw"
        assert "2024-01-01T10:00:00" in (arc_pair["pair_xmp.jpg"].resolved_timestamp or "")
        assert any(
            a.review_bucket == "variants" and "pair_xmp.dng" in a.source_path
            for a in p_inherit_nd.review_actions
        )
        core.execute_plan(p_inherit_nd.plan_token)
        assert not (cfg.needs_date_dir / "pair_xmp.dng").exists()

        # 3. NEEDS_DATE_REENTRY: --assign-date on still & RAW preserves
        #    manual_exact date against RAW 1992 EXIF inheritance (CODE-004)
        nd_jpg = write_synthetic_jpeg(
            cfg.needs_date_dir / "code004.jpg", size=(20, 14), color=(77, 155, 222)
        )
        nd_dng = write_synthetic_dng(
            cfg.needs_date_dir / "code004.dng",
            size=(20, 14),
            tags={"EXIF:DateTimeOriginal": "1992:03:04 08:00:00"},
        )
        from photo_library_agent.contracts import StagingJournalRecord
        from photo_library_agent.db.store import utc_now_iso
        from photo_library_agent.tools.fs_tx import AtomicFS

        now_iso = utc_now_iso()
        with core.db.transaction():
            core.db.upsert_staging_journal(
                StagingJournalRecord(
                    item_id="code004-jpg",
                    item_type="MEDIA",
                    needs_date_batch_id="b-c004",
                    source_path=str(cfg.inbox_dir / "c004" / "code004.jpg"),
                    current_path=str(nd_jpg),
                    original_inbox_folder="c004",
                    anomaly_reasons_json='["missing_date"]',
                    original_sha256=AtomicFS.sha256_file(nd_jpg),
                    file_size=nd_jpg.stat().st_size,
                    execution_state="NEEDS_DATE",
                    created_at=now_iso,
                    updated_at=now_iso,
                )
            )
            core.db.upsert_staging_journal(
                StagingJournalRecord(
                    item_id="code004-dng",
                    item_type="MEDIA",
                    needs_date_batch_id="b-c004",
                    source_path=str(cfg.inbox_dir / "c004" / "code004.dng"),
                    current_path=str(nd_dng),
                    original_inbox_folder="c004",
                    anomaly_reasons_json='["pre_1995"]',
                    original_sha256=AtomicFS.sha256_file(nd_dng),
                    file_size=nd_dng.stat().st_size,
                    execution_state="NEEDS_DATE",
                    created_at=now_iso,
                    updated_at=now_iso,
                )
            )
        p_c004 = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=["code004-jpg", "code004-dng"]),
            NeedsDateResolution(action="assign_date", value="2026-12-09 15:00:00"),
        )
        assert len(p_c004.archive_actions) == 1
        assert p_c004.archive_actions[0].date_source == "manual_exact"
        assert "2026-12-09 (15-00-00).jpg" in p_c004.archive_actions[0].target_path
        assert len(p_c004.review_actions) == 1
        assert p_c004.review_actions[0].review_bucket == "variants"
