"""Stage 1 XMP Priority, Stage 5 Dates, Video TZ, Tier 1/Tier 2 Anomaly tests (EVALS §2.1)."""

from __future__ import annotations

import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from photo_library_agent.contracts import NeedsDateFilter, NeedsDateResolution
from photo_library_agent.core import PhotoLibraryCore
from photo_library_agent.errors import PolicyError
from photo_library_agent.pipeline.stage5_dates import parse_filename_timestamp
from tests.fixtures.synthetic import (
    make_workspace_config,
    write_synthetic_avi,
    write_synthetic_dng,
    write_synthetic_jpeg,
    write_synthetic_mpeg,
    write_synthetic_png,
    write_synthetic_video_iso,
    write_synthetic_xmp,
)


def test_strict_filename_calendar_patterns() -> None:
    assert parse_filename_timestamp("2026-12-01 (19-02-11)_01.jpg") == datetime(
        2026, 12, 1, 19, 2, 11
    )
    assert parse_filename_timestamp("IMG_20260715_083045123.jpg") == datetime(
        2026, 7, 15, 8, 30, 45
    )
    assert parse_filename_timestamp("WhatsApp Video 2026-08-01 at 14.05.09 (1).mp4") == datetime(
        2026, 8, 1, 14, 5, 9
    )
    assert parse_filename_timestamp("photo_2025-02-28_10-11-12.jpg") == datetime(
        2025, 2, 28, 10, 11, 12
    )
    assert parse_filename_timestamp("IMG_20260230_100000.jpg") is None  # Impossible Feb 30
    assert parse_filename_timestamp("IMG_20250229_100000.jpg") is None  # Non-leap Feb 29
    assert parse_filename_timestamp("IMG_20240229_100000.jpg") == datetime(2024, 2, 29, 10, 0, 0)
    assert parse_filename_timestamp("12345678_120000.jpg") is None  # Invalid month 56
    assert parse_filename_timestamp("12340506_120000.jpg") == datetime(1234, 5, 6, 12, 0, 0)
    assert parse_filename_timestamp("IMG_20261301_100000.jpg") is None  # Month 13


def test_xmp_sidecar_binding_priority_and_nfc_nfd_parity(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    # RAW + JPG sharing stem + <stem>.xmp -> RAW gets <stem>.xmp
    # Self-contained photo <stem>.<ext>.xmp beats <stem>.xmp; ambiguous .jpg + .png -> unsupported
    dng = write_synthetic_dng(
        cfg.inbox_dir / "b1" / "DSC_001.dng",
        tags={"EXIF:DateTimeOriginal": "2026:12:01 10:00:00", "IFD0:Make": "Nikon"},
    )
    # Use different make so Stage 4 doesn't pair them and we verify Stage 1 binding directly
    jpg = write_synthetic_jpeg(
        cfg.inbox_dir / "b1" / "DSC_001.jpg",
        size=(10, 8),
        color=(10, 20, 30),
        tags={"EXIF:DateTimeOriginal": "2026:12:01 10:00:00", "IFD0:Make": "Canon"},
    )
    raw_fallback_xmp = write_synthetic_xmp(cfg.inbox_dir / "b1" / "DSC_001.xmp")

    # NFD Ukrainian filename + lowercase NFC .xmp fallback on unique file
    nfd_name = unicodedata.normalize("NFD", "Їжак_01.jpg")
    uk_jpg = write_synthetic_jpeg(cfg.inbox_dir / "b2" / nfd_name, size=(12, 8), color=(40, 50, 60))
    uk_xmp = write_synthetic_xmp(
        cfg.inbox_dir / "b2" / f"{unicodedata.normalize('NFC', 'їжак_01')}.xmp",
        date_created="2026-12-02T11:20:30+02:00",
    )

    # Ambiguous <stem>.xmp shared by .jpg + .png (no RAW) -> unsupported STANDALONE_XMP
    write_synthetic_jpeg(
        cfg.inbox_dir / "b3" / "mix.jpg",
        size=(14, 8),
        color=(70, 80, 90),
        tags={"EXIF:DateTimeOriginal": "2026:12:03 12:00:00"},
    )
    write_synthetic_png(
        cfg.inbox_dir / "b3" / "mix.png",
        size=(12, 10),
        tags={"EXIF:DateTimeOriginal": "2026:12:03 12:00:00"},
    )
    amb_xmp = write_synthetic_xmp(cfg.inbox_dir / "b3" / "mix.xmp")

    with PhotoLibraryCore(cfg) as core:
        plan = core.plan_inbox_ingest()
        arc_map = {Path(a.current_path).name: a for a in plan.archive_actions}
        rev_map = {Path(a.current_path).name: a for a in plan.review_actions}

        assert arc_map[dng.name].xmp_source_path == str(raw_fallback_xmp)
        assert arc_map[jpg.name].xmp_source_path is None
        assert arc_map[uk_jpg.name].xmp_source_path == str(uk_xmp)
        assert arc_map[uk_jpg.name].requires_staged_write is True
        # Self-contained photo's discarded .xmp goes to _review/unsupported/ keeping original name
        assert Path(arc_map[uk_jpg.name].xmp_target_path or "") == (
            cfg.review_bucket_dir("unsupported") / uk_xmp.name
        )
        assert amb_xmp.name in rev_map and rev_map[amb_xmp.name].review_bucket == "unsupported"


def test_video_timezone_legacy_avi_and_zeroed_secondary_tags(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+09:00")

    # 1. Self-contained MP4 in UTC (naive mvhd/mdhd 17:02:11Z -> +09:00 = 2026-12-02 02:02:11)
    mp4_utc = write_synthetic_video_iso(
        cfg.inbox_dir / "utc_clip.mp4",
        major_brand=b"mp42",
        compat_brands=b"mp42isom",
        duration_sec=10,
        creation_utc=datetime(2026, 12, 1, 17, 2, 11, tzinfo=UTC),
    )

    # 2. MOV with Keys:CreationDate explicit -05:00 + zeroed mvhd -> Direct Move!
    mov_explicit = write_synthetic_video_iso(
        cfg.inbox_dir / "nyc.mov",
        duration_sec=10,
        creation_utc=None,
        tags={"Keys:CreationDate": "2026:12:01 19:02:11-05:00"},
    )

    # 3. Legacy AVI preserves naive RIFF:DateTimeOriginal wall clock via .xmp write (DEC-048)
    avi_naive = write_synthetic_avi(cfg.inbox_dir / "retro.avi", idit_date="2026:12:01 19:02:11")

    # 4. Photo with valid DTO & zeroed CreateDate -> ignored safely, archives Direct Move
    photo_zero_sec = write_synthetic_jpeg(
        cfg.inbox_dir / "sec_zero.jpg",
        tags={
            "EXIF:DateTimeOriginal": "2026:12:01 18:00:00",
            "EXIF:CreateDate": "0000:00:00 00:00:00",
        },
    )

    with PhotoLibraryCore(cfg) as core:
        plan = core.plan_inbox_ingest()
        assert not plan.needs_date_actions
        arc_map = {Path(a.current_path).name: a for a in plan.archive_actions}

        assert "2026-12-02 (02-02-11).mp4" in arc_map[mp4_utc.name].target_path
        assert arc_map[mp4_utc.name].requires_staged_write is True

        assert "2026-12-01 (19-02-11).mov" in arc_map[mov_explicit.name].target_path
        assert arc_map[mov_explicit.name].requires_staged_write is False

        assert "2026-12-01 (19-02-11).avi" in arc_map[avi_naive.name].target_path
        assert arc_map[avi_naive.name].requires_staged_write is True
        assert arc_map[avi_naive.name].xmp_target_path == str(
            Path(arc_map[avi_naive.name].target_path).with_name("2026-12-01 (19-02-11).avi.xmp")
        )

        assert arc_map[photo_zero_sec.name].requires_staged_write is False

        res = core.execute_plan(plan.plan_token)
        assert res.status == "SUCCEEDED"
        avi_xmp_out = Path(arc_map[avi_naive.name].xmp_target_path or "")
        tags_map, _ = core.exiftool.read_tags_batch([avi_xmp_out])
        assert tags_map[avi_xmp_out]["XMP-photoshop:DateCreated"] == "2026:12:01 19:02:11+09:00"


def test_tier1_and_tier2_anomalies_batch_outlier_and_tz_drift(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")
    tomorrow = (datetime.now(UTC) + timedelta(days=3)).strftime("%Y:%m:%d %H:%M:%S")

    # Folder 'event': 5 clean Sony photos in 2026-07 + Tier1 1970 + Make/Model absent 1980
    for i in range(5):
        write_synthetic_jpeg(
            cfg.inbox_dir / "event" / f"ok_{i}.jpg",
            size=(10 + i, 10),
            tags={
                "EXIF:DateTimeOriginal": f"2026:07:10 12:0{i}:00",
                "ExifIFD:OffsetTimeOriginal": "+02:00",
                "IFD0:Make": "Sony",
                "IFD0:Model": "A7C",
                "ExifIFD:BodySerialNumber": "SN-MAIN",
                "GPS:GPSLatitude": "50.45",
                "GPS:GPSLatitudeRef": "N",
                "GPS:GPSLongitude": "30.52",
                "GPS:GPSLongitudeRef": "E",
            },
        )

    # Batch outlier Canon (2024 vs 2026 cluster); Tier-1 1970 excluded from denominator
    write_synthetic_jpeg(
        cfg.inbox_dir / "event" / "canon_outlier.jpg",
        size=(21, 10),
        tags={
            "EXIF:DateTimeOriginal": "2024:07:10 12:00:00",
            "ExifIFD:OffsetTimeOriginal": "+02:00",
            "IFD0:Make": "Canon",
            "IFD0:Model": "R6",
        },
    )
    write_synthetic_jpeg(
        cfg.inbox_dir / "event" / "tier1_1970.jpg",
        size=(22, 10),
        tags={"EXIF:DateTimeOriginal": "1970:01:01 00:00:00"},
    )
    write_synthetic_jpeg(
        cfg.inbox_dir / "event" / "tier1_future.jpg",
        size=(23, 10),
        tags={"EXIF:DateTimeOriginal": tomorrow, "IFD0:Make": "Sony", "IFD0:Model": "A7C"},
    )
    write_synthetic_jpeg(
        cfg.inbox_dir / "event" / "tier1_pre1995.jpg",
        size=(24, 10),
        tags={
            "EXIF:DateTimeOriginal": "1992:05:01 12:00:00",
            "IFD0:Make": "Nikon",
            "IFD0:Model": "F",
        },
    )
    # 1980-01-01 00:02:00 -> Tier1 epoch_reset; 2000-01-01 12:00 WITH Make/Model -> clean!
    write_synthetic_jpeg(
        cfg.inbox_dir / "event" / "tier1_1980.jpg",
        size=(25, 10),
        tags={
            "EXIF:DateTimeOriginal": "1980:01:01 00:02:00",
            "IFD0:Make": "Sony",
            "IFD0:Model": "A7C",
        },
    )
    write_synthetic_jpeg(
        cfg.inbox_dir / "ok_y2k" / "y2k_cam.jpg",
        size=(26, 10),
        tags={
            "EXIF:DateTimeOriginal": "2000:01:01 12:00:00",
            "IFD0:Make": "Sony",
            "IFD0:Model": "D700",
        },
    )

    # TZ drift: unknown_camera <= 48h & <= 500m with -05:00 offset -> flagged!
    # unknown_camera cannot outvote named device when named device exists.
    write_synthetic_jpeg(
        cfg.inbox_dir / "event" / "drift_unknown.jpg",
        size=(27, 10),
        tags={
            "EXIF:DateTimeOriginal": "2026:07:10 12:30:00",
            "ExifIFD:OffsetTimeOriginal": "-05:00",
            "GPS:GPSLatitude": "50.451",
            "GPS:GPSLatitudeRef": "N",
            "GPS:GPSLongitude": "30.521",
            "GPS:GPSLongitudeRef": "E",
        },
    )

    # web_export_chaos: missing Make/Model AND |EXIF - XMP| > 60s
    write_synthetic_jpeg(
        cfg.inbox_dir / "web_dir" / "export.jpg",
        size=(28, 10),
        tags={
            "EXIF:DateTimeOriginal": "2026:09:01 10:00:00",
            "XMP:DateCreated": "2026:09:01 10:05:00",
        },
    )

    # tag_discrepancy: |DTO - CreateDate| > 24h
    write_synthetic_jpeg(
        cfg.inbox_dir / "web_dir" / "discrep.jpg",
        size=(29, 10),
        tags={
            "EXIF:DateTimeOriginal": "2026:09:01 10:00:00",
            "EXIF:CreateDate": "2026:09:05 10:00:00",
            "IFD0:Make": "Fuji",
        },
    )

    with PhotoLibraryCore(cfg) as core:
        plan = core.plan_inbox_ingest()
        nd_map = {Path(a.current_path).name: a.anomaly_reasons for a in plan.needs_date_actions}
        arc_names = {Path(a.current_path).name for a in plan.archive_actions}

        assert "y2k_cam.jpg" in arc_names
        for i in range(5):
            assert f"ok_{i}.jpg" in arc_names

        assert "batch_outlier" in nd_map["canon_outlier.jpg"]
        assert "epoch_reset" in nd_map["tier1_1970.jpg"]
        assert "future_date" in nd_map["tier1_future.jpg"]
        assert "pre_1995" in nd_map["tier1_pre1995.jpg"]
        assert "epoch_reset" in nd_map["tier1_1980.jpg"]
        assert "tz_drift" in nd_map["drift_unknown.jpg"]
        assert "web_export_chaos" in nd_map["export.jpg"]
        assert "tag_discrepancy" in nd_map["discrep.jpg"]


def test_tz_drift_50_50_tie_gt_500m_and_video_gps_timezonefinder(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz=None)  # Test GPS timezonefinder fallback!

    # 1. Video with UTC MediaCreateDate & Tokyo GPS (lat=35.68, lon=139.77) -> Asia/Tokyo (+09:00)
    vid_tokyo = write_synthetic_video_iso(
        cfg.inbox_dir / "gps_vid" / "tokyo.mp4",
        major_brand=b"mp42",
        compat_brands=b"mp42isom",
        duration_sec=5,
        creation_utc=datetime(2026, 5, 1, 10, 0, 0, tzinfo=UTC),
        tags={
            "Keys:GPSCoordinates": "35.68, 139.77, 10",
            "UserData:GPSCoordinates": "+35.68+139.77/",
        },
    )

    # 2. Two named cameras split 50/50 (+02:00 vs -05:00) within 48h & 500m -> no tz_drift;
    # video with raw MediaCreateDate UTC (0) must NOT cast a +00:00 vote!
    write_synthetic_jpeg(
        cfg.inbox_dir / "tie_dir" / "cam_a.jpg",
        size=(10, 10),
        tags={
            "EXIF:DateTimeOriginal": "2026:06:01 12:00:00",
            "ExifIFD:OffsetTimeOriginal": "+02:00",
            "IFD0:Make": "Sony",
            "IFD0:Model": "A1",
            "GPS:GPSLatitude": "50.45",
            "GPS:GPSLatitudeRef": "N",
            "GPS:GPSLongitude": "30.52",
            "GPS:GPSLongitudeRef": "E",
        },
    )
    write_synthetic_jpeg(
        cfg.inbox_dir / "tie_dir" / "cam_b.jpg",
        size=(12, 10),
        tags={
            "EXIF:DateTimeOriginal": "2026:06:01 12:01:00",
            "ExifIFD:OffsetTimeOriginal": "-05:00",
            "IFD0:Make": "Nikon",
            "IFD0:Model": "Z8",
            "GPS:GPSLatitude": "50.4501",
            "GPS:GPSLatitudeRef": "N",
            "GPS:GPSLongitude": "30.5201",
            "GPS:GPSLongitudeRef": "E",
        },
    )
    write_synthetic_video_iso(
        cfg.inbox_dir / "tie_dir" / "utc_cam_c.mp4",
        major_brand=b"mp42",
        compat_brands=b"mp42isom",
        duration_sec=5,
        creation_utc=datetime(2026, 6, 1, 10, 2, 0, tzinfo=UTC),
        tags={"Keys:Make": "GoPro", "Keys:Model": "Hero"},
    )

    # 3. Spatial GPS > 500m apart inside <=48h splits clusters (no false cross-city tz_drift!)
    for i in range(2):
        write_synthetic_jpeg(
            cfg.inbox_dir / "far_dir" / f"kyiv_{i}.jpg",
            size=(14 + i, 10),
            tags={
                "EXIF:DateTimeOriginal": f"2026:06:01 12:0{i}:00",
                "ExifIFD:OffsetTimeOriginal": "+03:00",
                "IFD0:Make": "Sony",
                "IFD0:Model": f"S{i}",
                "GPS:GPSLatitude": "50.45",
                "GPS:GPSLatitudeRef": "N",
                "GPS:GPSLongitude": "30.52",
                "GPS:GPSLongitudeRef": "E",
            },
        )
    write_synthetic_jpeg(
        cfg.inbox_dir / "far_dir" / "london.jpg",
        size=(18, 10),
        tags={
            "EXIF:DateTimeOriginal": "2026:06:01 15:00:00",
            "ExifIFD:OffsetTimeOriginal": "+01:00",
            "IFD0:Make": "Canon",
            "IFD0:Model": "M50",
            "GPS:GPSLatitude": "51.50",
            "GPS:GPSLatitudeRef": "N",
            "GPS:GPSLongitude": "0.12",
            "GPS:GPSLongitudeRef": "W",
        },
    )

    with PhotoLibraryCore(cfg) as core:
        plan = core.plan_inbox_ingest()
        assert not plan.needs_date_actions, f"Unexpected needs_date: {plan.needs_date_actions}"
        arc_map = {Path(a.current_path).name: a for a in plan.archive_actions}
        assert arc_map[vid_tokyo.name].target_tz == "Asia/Tokyo"
        assert "2026-05-01 (19-00-00).mp4" in arc_map[vid_tokyo.name].target_path


def test_offset_preservation_dst_legacy_mpeg_avi_xmp_and_web_export_gates(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="Europe/Kyiv")

    # 1. Photo +00:00 and +09:00 under Europe/Kyiv keep EXIF wall-clock & offset (CODE-001/002)
    photo_utc0 = write_synthetic_jpeg(
        cfg.inbox_dir / "london_00.jpg",
        size=(10, 10),
        tags={
            "EXIF:DateTimeOriginal": "2026:05:01 12:00:00",
            "ExifIFD:OffsetTimeOriginal": "+00:00",
            "IFD0:Make": "Sony",
        },
    )
    photo_tokyo = write_synthetic_jpeg(
        cfg.inbox_dir / "tokyo_09.jpg",
        size=(12, 10),
        tags={
            "EXIF:DateTimeOriginal": "2026:05:01 12:00:00",
            "ExifIFD:OffsetTimeOriginal": "+09:00",
            "IFD0:Make": "Sony",
        },
    )
    # 2. Naive photos in winter (+02:00) vs summer (+03:00) under ZoneInfo("Europe/Kyiv")
    kyiv_winter = write_synthetic_jpeg(
        cfg.inbox_dir / "kyiv_jan.jpg",
        size=(14, 10),
        tags={"EXIF:DateTimeOriginal": "2026:01:15 10:00:00", "IFD0:Make": "Canon"},
    )
    kyiv_summer = write_synthetic_jpeg(
        cfg.inbox_dir / "kyiv_jul.jpg",
        size=(16, 10),
        tags={"EXIF:DateTimeOriginal": "2026:07:15 10:00:00", "IFD0:Make": "Canon"},
    )
    # 3. Naive video XMP preserves local wall clock in Europe/Kyiv (12:00, NOT UTC shift) (DEC-043)
    vid_xmp_naive = write_synthetic_video_iso(
        cfg.inbox_dir / "xmp_only.mp4",
        major_brand=b"mp42",
        compat_brands=b"mp42isom",
        duration_sec=4,
        creation_utc=None,
        tags={"XMP:DateCreated": "2026:07:15 12:00:00"},
    )
    # 4. Legacy .mpeg + .xmp -> Staged; .avi differing offset vs UTC -> Staged (SPEC-007.2);
    #    matching .avi offset + UTC -> Direct Move (DEC-048)
    mpeg_clip = write_synthetic_mpeg(cfg.inbox_dir / "old_cam.mpeg")
    write_synthetic_xmp(
        cfg.inbox_dir / "old_cam.mpeg.xmp", date_created="2026-07-15T14:00:00+03:00"
    )
    avi_offset_diff = write_synthetic_avi(
        cfg.inbox_dir / "avi_diff_off.avi", idit_date="2026:07:15 12:00:00"
    )
    write_synthetic_xmp(
        cfg.inbox_dir / "avi_diff_off.avi.xmp", date_created="2026-07-15T09:00:00+00:00"
    )
    avi_offset_match = write_synthetic_avi(
        cfg.inbox_dir / "avi_match_off.avi",
        width=80,
        height=60,
        idit_date="2026:07:15 12:00:00",
    )
    write_synthetic_xmp(
        cfg.inbox_dir / "avi_match_off.avi.xmp", date_created="2026-07-15T12:00:00+03:00"
    )

    # 5. Staged assign_date with +09:00 keeps +09:00 in Stage 8 EXIF write (CODE-001)
    manual_off = write_synthetic_jpeg(cfg.inbox_dir / "manual_off.jpg", size=(10, 12))
    # 6. Video web_export_chaos, 25h tz_drift, unknown_camera outlier, CreateDate-only export
    vid_web = write_synthetic_video_iso(
        cfg.inbox_dir / "2020-01-01 (00-00-00).mov",
        duration_sec=5,
        creation_utc=datetime(2026, 7, 15, 10, 0, 0, tzinfo=UTC),
    )
    for i in range(6):
        write_synthetic_jpeg(
            cfg.inbox_dir / "drift25" / f"ref_{i}.jpg",
            size=(20 + i, 10),
            tags={
                "EXIF:DateTimeOriginal": f"2026:08:01 12:0{i}:00",
                "ExifIFD:OffsetTimeOriginal": "+03:00",
                "IFD0:Make": "Sony",
                "IFD0:Model": "A7",
            },
        )
    # Check 14h spread across devices (+03:00 vs -11:00)
    write_synthetic_jpeg(
        cfg.inbox_dir / "drift25" / "dev_ref.jpg",
        size=(31, 10),
        tags={
            "EXIF:DateTimeOriginal": "2026:08:01 12:10:00",
            "ExifIFD:OffsetTimeOriginal": "+14:00",
            "IFD0:Make": "Leica",
            "IFD0:Model": "M11",
        },
    )
    write_synthetic_jpeg(
        cfg.inbox_dir / "drift25" / "dev_minus11.jpg",
        size=(32, 10),
        tags={
            "EXIF:DateTimeOriginal": "2026:08:01 12:11:00",
            "ExifIFD:OffsetTimeOriginal": "-11:00",
            "IFD0:Make": "Nikon",
            "IFD0:Model": "Zf",
        },
    )
    write_synthetic_jpeg(
        cfg.inbox_dir / "drift25" / "unknown_out.jpg",
        size=(33, 10),
        tags={"EXIF:DateTimeOriginal": "2024:01:01 12:00:00"},
    )
    # web_export_chaos CreateDate-only photo (no DTO -> SPEC-003.2 blocks confirm_existing)
    web_cdt_only = write_synthetic_jpeg(
        cfg.inbox_dir / "web_cdt" / "web_cdt_only.jpg",
        size=(34, 10),
        tags={"EXIF:CreateDate": "2026:09:01 10:00:00", "XMP:DateCreated": "2026:09:01 10:05:00"},
    )

    with PhotoLibraryCore(cfg) as core:
        # 25h drift with majority at +14:00 vs -11:00 (1500 mins diff)
        write_synthetic_jpeg(
            cfg.inbox_dir / "drift_plus14" / "maj_1.jpg",
            size=(40, 10),
            tags={
                "EXIF:DateTimeOriginal": "2026:08:05 12:00:00",
                "ExifIFD:OffsetTimeOriginal": "+14:00",
                "IFD0:Make": "Sony",
                "IFD0:Model": "A1",
            },
        )
        write_synthetic_jpeg(
            cfg.inbox_dir / "drift_plus14" / "maj_2.jpg",
            size=(41, 10),
            tags={
                "EXIF:DateTimeOriginal": "2026:08:05 12:01:00",
                "ExifIFD:OffsetTimeOriginal": "+14:00",
                "IFD0:Make": "Canon",
                "IFD0:Model": "R1",
            },
        )
        write_synthetic_jpeg(
            cfg.inbox_dir / "drift_plus14" / "drift_25h.jpg",
            size=(42, 10),
            tags={
                "EXIF:DateTimeOriginal": "2026:08:05 12:02:00",
                "ExifIFD:OffsetTimeOriginal": "-11:00",
                "IFD0:Make": "Fuji",
                "IFD0:Model": "X100",
            },
        )

        p1 = core.plan_inbox_ingest()
        arc = {Path(a.current_path).name: a for a in p1.archive_actions}
        nd = {Path(a.current_path).name: a for a in p1.needs_date_actions}

        assert arc[photo_utc0.name].target_tz == "+00:00"
        assert "2026-05-01 (12-00-00).jpg" in arc[photo_utc0.name].target_path
        assert arc[photo_utc0.name].requires_staged_write is False

        assert arc[photo_tokyo.name].target_tz == "+09:00"
        assert "+02:00" in (arc[kyiv_winter.name].resolved_timestamp or "")
        assert "+03:00" in (arc[kyiv_summer.name].resolved_timestamp or "")
        assert "2026-07-15 (12-00-00).mp4" in arc[vid_xmp_naive.name].target_path

        assert arc[mpeg_clip.name].requires_staged_write is True
        assert arc[avi_offset_diff.name].requires_staged_write is True
        assert arc[avi_offset_match.name].requires_staged_write is False

        assert "web_export_chaos" in nd[vid_web.name].anomaly_reasons
        assert "batch_outlier" in nd[next(k for k in nd if k == "unknown_out.jpg")].anomaly_reasons
        assert "tz_drift" in nd["drift_25h.jpg"].anomaly_reasons
        assert "web_export_chaos" in nd[web_cdt_only.name].anomaly_reasons

        res1 = core.execute_plan(p1.plan_token)
        assert res1.status == "SUCCEEDED"

        # confirm_existing MUST reject CreateDate-only web_export_chaos photo (SPEC-003.2)
        nd_items = {Path(i.source_path).name: i.item_id for i in core.list_needs_date().items}
        with pytest.raises(PolicyError, match="valid EXIF/container"):
            core.plan_needs_date_resolution(
                NeedsDateFilter(item_ids=[nd_items[web_cdt_only.name]]),
                NeedsDateResolution(action="confirm_existing"),
            )

        # assign_date +09:00 preserves +09:00 offset into Stage 8 EXIF write!
        p2 = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[nd_items[manual_off.name]]),
            NeedsDateResolution(action="assign_date", value="2026-05-01 12:00:00+09:00"),
        )
        assert p2.archive_actions[0].target_tz == "+09:00"
        assert (p2.archive_actions[0].resolved_timestamp or "").endswith("+09:00")
        res2 = core.execute_plan(p2.plan_token)
        assert res2.status == "SUCCEEDED"
        arc_manual = Path(p2.archive_actions[0].target_path)
        assert arc_manual.exists()
        mtags, _ = core.exiftool.read_tags_batch([arc_manual])
        assert mtags[arc_manual]["XMP-photoshop:DateCreated"] == "2026:05:01 12:00:00+09:00"
        assert mtags[arc_manual]["ExifIFD:DateTimeOriginal"] == "2026:05:01 12:00:00"
