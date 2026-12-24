"""_needs_date/ Action Validation Matrix, DEC-052/053 Re-Entry, Approx & Cursors tests."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from photo_library_agent.contracts import NeedsDateFilter, NeedsDateResolution
from photo_library_agent.core import PhotoLibraryCore
from photo_library_agent.errors import PolicyError
from tests.fixtures.synthetic import (
    make_workspace_config,
    write_synthetic_avi,
    write_synthetic_dng,
    write_synthetic_jpeg,
    write_synthetic_png,
    write_synthetic_video_iso,
    write_synthetic_xmp,
)


def test_needs_date_validation_matrix_tz_retag_confirm_existing_and_dec053(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    with PhotoLibraryCore(cfg) as core:
        # 1. Seed _needs_date/ items across multiple anomaly types
        f_missing = write_synthetic_png(cfg.inbox_dir / "a" / "scan.png", size=(10, 10))
        write_synthetic_jpeg(
            cfg.inbox_dir / "a" / "old.jpg",
            size=(12, 10),
            tags={"EXIF:DateTimeOriginal": "1993:06:15 11:00:00", "IFD0:Make": "Kodak"},
        )
        f_discrep = write_synthetic_jpeg(
            cfg.inbox_dir / "b" / "discrep.jpg",
            size=(14, 10),
            tags={
                "EXIF:DateTimeOriginal": "2026:08:01 10:00:00",
                "EXIF:CreateDate": "2026:08:05 10:00:00",
                "IFD0:Make": "Canon",
            },
        )
        f_fn_diff = write_synthetic_jpeg(
            cfg.inbox_dir / "b" / "2026-08-10 (10-00-00).jpg",
            size=(16, 10),
            tags={"EXIF:DateTimeOriginal": "2026:08:01 10:00:00", "IFD0:Make": "Canon"},
        )
        f_vid = write_synthetic_video_iso(
            cfg.inbox_dir / "b" / "clip.mov",
            duration_sec=10,
            creation_utc=datetime(2026, 8, 1, 10, 0, 0, tzinfo=UTC),
            tags={"Keys:CreationDate": "2026:08:01 12:00:00+02:00", "Keys:Make": "Apple"},
        )
        # Flag clip with tag_discrepancy via filename offset by > 24h? Rename it ->
        f_vid_ren = cfg.inbox_dir / "b" / "2026-08-15 (12-00-00).mov"
        f_vid.rename(f_vid_ren)

        # Unselected _needs_date/ RAW sharing stem must stay untouched (DEC-053)
        f_unselected_raw = write_synthetic_dng(
            cfg.inbox_dir / "a" / "scan.dng",
            size=(10, 10),
            tags={"EXIF:DateTimeOriginal": "1970:01:01 00:00:00"},
        )

        p1 = core.plan_inbox_ingest()
        assert len(p1.needs_date_actions) == 6
        r1 = core.execute_plan(p1.plan_token)
        assert r1.needs_date_count == 6

        # Forbidden validations (DEC-039)
        batch_missing = core.list_needs_date(NeedsDateFilter(reason="missing_date"))
        assert len(batch_missing.items) == 1
        with pytest.raises(PolicyError):
            core.plan_needs_date_resolution(
                NeedsDateFilter(item_ids=[batch_missing.items[0].item_id]),
                NeedsDateResolution(action="clock_shift", value="+1h"),
            )
        with pytest.raises(PolicyError):
            core.plan_needs_date_resolution(
                NeedsDateFilter(item_ids=[batch_missing.items[0].item_id]),
                NeedsDateResolution(action="tz_retag", value="+03:00"),
            )
        with pytest.raises(PolicyError):
            core.plan_needs_date_resolution(
                NeedsDateFilter(item_ids=[batch_missing.items[0].item_id]),
                NeedsDateResolution(action="confirm_existing"),
            )

        # pre_1995 rejected without --confirm-pre-1995, succeeds with flag (Direct Move!)
        batch_pre95 = core.list_needs_date(NeedsDateFilter(reason="pre_1995"))
        pre95_id = next(i.item_id for i in batch_pre95.items if "old.jpg" in i.source_path)
        with pytest.raises(PolicyError):
            core.plan_needs_date_resolution(
                NeedsDateFilter(item_ids=[pre95_id]),
                NeedsDateResolution(action="confirm_existing", confirm_pre_1995=False),
            )
        p_pre95 = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[pre95_id]),
            NeedsDateResolution(action="confirm_existing", confirm_pre_1995=True),
        )
        assert p_pre95.archive_actions[0].requires_staged_write is False
        assert p_pre95.archive_actions[0].pre_1995_confirmed is True
        core.execute_plan(p_pre95.plan_token)

        # Direct Move vs Staged Write truth table for tag_discrepancy:
        # - |DTO - CreateDate| > 24h -> Staged Write aligns CreateDate to DTO
        # - |EXIF - filename| > 24h only -> Direct Move!
        nd_all = {Path(i.source_path).name: i.item_id for i in core.list_needs_date().items}
        p_discrep = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[nd_all[f_discrep.name]]),
            NeedsDateResolution(action="confirm_existing"),
        )
        assert p_discrep.archive_actions[0].requires_staged_write is True
        core.execute_plan(p_discrep.plan_token)

        p_fndiff = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[nd_all[f_fn_diff.name]]),
            NeedsDateResolution(action="confirm_existing"),
        )
        assert p_fndiff.archive_actions[0].requires_staged_write is False
        core.execute_plan(p_fndiff.plan_token)

        # tz_retag on video (DEC-052): preserves wall clock 12:00:00, updates offset + UTC!
        p_tz = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[nd_all[f_vid_ren.name]]),
            NeedsDateResolution(action="tz_retag", value="-05:00"),
        )
        core.execute_plan(p_tz.plan_token)
        archived_mov = (
            cfg.archive_root / "2026" / "08 Серпень" / "2026-08-01" / "2026-08-01 (12-00-00).mov"
        )
        assert archived_mov.exists()
        vtags, _ = core.exiftool.read_tags_batch([archived_mov])
        assert vtags[archived_mov]["Keys:CreationDate"] == "2026:08:01 12:00:00-05:00"
        assert vtags[archived_mov]["Track1:MediaCreateDate"] == "2026:08:01 17:00:00"

        # DEC-053: Resolving scan.png alone must NOT touch unselected scan.dng in _needs_date/!
        p_scan = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[nd_all[f_missing.name]]),
            NeedsDateResolution(action="assign_date", value="2026-08-02 09:00:00"),
        )
        assert len(p_scan.archive_actions) == 1
        assert len(p_scan.review_actions) == 0
        core.execute_plan(p_scan.plan_token)
        assert (cfg.needs_date_dir / f_unselected_raw.name).exists()


def test_day_month_year_approx_cursors_and_same_second_collisions(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    # Pre-seed an exact photo in archive at 2026-06-15 13:00:00 so day_approx skips 13:00:00!
    arc_exact = (
        cfg.archive_root / "2026" / "06 Червень" / "2026-06-15" / "2026-06-15 (13-00-00).jpg"
    )
    write_synthetic_jpeg(
        arc_exact, size=(8, 8), tags={"EXIF:DateTimeOriginal": "2026:06:15 13:00:00"}
    )

    with PhotoLibraryCore(cfg) as core:
        core.index_archive()

        # Put 4 undated files into _needs_date/: 2 for day_approx + 2 for month_approx (incl. AVI!)
        write_synthetic_jpeg(cfg.inbox_dir / "IMG_0010.jpg", size=(10, 10), color=(1, 1, 1))
        write_synthetic_jpeg(cfg.inbox_dir / "IMG_0002.jpg", size=(12, 10), color=(2, 2, 2))
        write_synthetic_jpeg(cfg.inbox_dir / "scan_002.jpg", size=(14, 10), color=(3, 3, 3))
        write_synthetic_avi(cfg.inbox_dir / "scan_001.avi")
        p_in = core.plan_inbox_ingest()
        core.execute_plan(p_in.plan_token)

        items = {Path(i.source_path).name: i.item_id for i in core.list_needs_date().items}

        # day_approx 2026-06-15: IMG_0002 < IMG_0010, skips 13:00:00 -> 13:00:01 & 13:00:11!
        p_day = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[items["IMG_0010.jpg"], items["IMG_0002.jpg"]]),
            NeedsDateResolution(action="assign_approx", value="2026-06-15"),
        )
        day_targets = {
            Path(a.source_path).name: Path(a.target_path).name for a in p_day.archive_actions
        }
        assert day_targets["IMG_0002.jpg"] == "2026-06-15 (13-00-01).jpg"
        assert day_targets["IMG_0010.jpg"] == "2026-06-15 (13-00-11).jpg"
        core.execute_plan(p_day.plan_token)

        # month_approx on 2009-07: scan_001.avi -> 0001 (+ .avi.xmp!), scan_002.jpg -> 0002
        p_mon1 = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[items["scan_002.jpg"], items["scan_001.avi"]]),
            NeedsDateResolution(action="assign_approx", value="2009-07"),
        )
        mon1_targets = {Path(a.source_path).name: a for a in p_mon1.archive_actions}
        assert Path(mon1_targets["scan_001.avi"].target_path).name == "2009-07 (0001).avi"
        assert (
            Path(mon1_targets["scan_001.avi"].xmp_target_path or "").name
            == "2009-07 (0001).avi.xmp"
        )
        assert Path(mon1_targets["scan_002.jpg"].target_path).name == "2009-07 (0002).jpg"
        core.execute_plan(p_mon1.plan_token)

        cursor = core.db.get_folder_cursor("2009-07")
        assert cursor is not None
        assert cursor.max_counter_seq == 2
        assert cursor.anchor_date == "2009-07-01"
        assert cursor.anchor_time == "09:00:10"

        # Next month_approx batch continues at (0003) and advances past 23:59:59 -> overflow warn!
        core.db.upsert_folder_cursor_monotonic("2009-07", "2009-07-01", "23:59:58", 2)
        write_synthetic_jpeg(cfg.inbox_dir / "more_1.jpg", size=(16, 10), color=(4, 4, 4))
        write_synthetic_jpeg(cfg.inbox_dir / "more_2.jpg", size=(18, 10), color=(5, 5, 5))
        p_in2 = core.plan_inbox_ingest()
        core.execute_plan(p_in2.plan_token)
        more_ids = [i.item_id for i in core.list_needs_date().items]
        p_mon2 = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=more_ids),
            NeedsDateResolution(action="assign_approx", value="2009-07"),
        )
        assert any(w.code == "folder_cursor_day_overflow" for w in p_mon2.warnings)
        seq_ts = {a.counter_seq: a.resolved_timestamp for a in p_mon2.archive_actions}
        assert "2009-07-01T23:59:59" in (seq_ts[3] or "")
        assert "2009-07-02T09:00:00" in (seq_ts[4] or "")
        core.execute_plan(p_mon2.plan_token)

        # Verify archive same-second collision + discarded .xmp into _review/unsupported/ (DEC-040)
        write_synthetic_jpeg(
            cfg.inbox_dir / "same_second.jpg",
            size=(20, 20),
            color=(99, 1, 2),
            tags={"EXIF:DateTimeOriginal": "2026:06:15 13:00:00"},
        )
        disc_xmp = write_synthetic_xmp(cfg.inbox_dir / "same_second.jpg.xmp")
        p_col = core.plan_inbox_ingest()
        assert Path(p_col.archive_actions[0].target_path).name == "2026-06-15 (13-00-00)_01.jpg"
        assert Path(p_col.archive_actions[0].xmp_target_path or "") == (
            cfg.review_bucket_dir("unsupported") / disc_xmp.name
        )
        core.execute_plan(p_col.plan_token)
        assert (cfg.review_bucket_dir("unsupported") / disc_xmp.name).exists()
        assert (
            cfg.archive_root / "2026" / "06 Червень" / "2026-06-15" / "2026-06-15 (13-00-00)_01.jpg"
        ).exists()


def test_confirm_existing_inherited_raw_raw_avi_matrix_year_approx_and_warnings(
    tmp_path: Path,
) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    with PhotoLibraryCore(cfg) as core:
        # 1. CODE-003 + SPEC-001: Undated JPG inherits valid 2024 date from paired RAW,
        #    then enters _needs_date/ via batch_outlier (vs 5x 2026 Sony cluster) with
        #    date_source='inherited_raw'. confirm_existing MUST force requires_staged_write=True!
        for i in range(5):
            write_synthetic_jpeg(
                cfg.inbox_dir / "pair_out" / f"cluster_{i}.jpg",
                size=(10 + i, 10),
                tags={"EXIF:DateTimeOriginal": f"2026:07:10 12:0{i}:00", "IFD0:Make": "Sony"},
            )
        write_synthetic_jpeg(
            cfg.inbox_dir / "pair_out" / "old_inh.jpg", size=(16, 12), color=(1, 2, 3)
        )
        write_synthetic_dng(
            cfg.inbox_dir / "pair_out" / "old_inh.dng",
            size=(16, 12),
            tags={"EXIF:DateTimeOriginal": "2024:04:05 07:08:09"},
        )

        # 2. RAW tag_discrepancy without .xmp (Direct Move) vs RAW with .xmp (Staged Write)
        #    vs legacy AVI tag_discrepancy (Staged Write) + PNG dec030 warning
        write_synthetic_dng(
            cfg.inbox_dir / "dis" / "raw_noxmp.dng",
            size=(16, 12),
            tags={
                "EXIF:DateTimeOriginal": "2026:01:02 10:00:00",
                "EXIF:CreateDate": "2026:01:05 10:00:00",
            },
        )
        write_synthetic_dng(
            cfg.inbox_dir / "dis" / "raw_withxmp.dng",
            size=(16, 12),
            tags={
                "EXIF:DateTimeOriginal": "2026:01:03 10:00:00",
                "EXIF:CreateDate": "2026:01:06 10:00:00",
            },
        )
        write_synthetic_xmp(
            cfg.inbox_dir / "dis" / "raw_withxmp.dng.xmp", date_created="2026-01-03T10:00:00+02:00"
        )
        write_synthetic_avi(
            cfg.inbox_dir / "dis" / "2026-02-01 (10-00-00).avi", idit_date="2026:01:04 10:00:00"
        )
        write_synthetic_png(cfg.inbox_dir / "yr1.png", size=(10, 10))
        write_synthetic_jpeg(cfg.inbox_dir / "yr2.jpg", size=(12, 10), color=(9, 8, 7))
        write_synthetic_jpeg(cfg.inbox_dir / "yr3.jpg", size=(14, 10), color=(7, 8, 9))

        p_in = core.plan_inbox_ingest()
        nd_map = {Path(a.source_path).name: a for a in p_in.needs_date_actions}
        assert nd_map["old_inh.jpg"].date_source == "inherited_raw"
        assert nd_map["old_inh.jpg"].anomaly_reasons == ["batch_outlier"]
        core.execute_plan(p_in.plan_token)

        # CODE-008.1: explicit item_ids=[] returns empty NeedsDateBatch
        empty_batch = core.list_needs_date(NeedsDateFilter(item_ids=[]))
        assert len(empty_batch.items) == 0

        items = {Path(i.source_path).name: i.item_id for i in core.list_needs_date().items}

        # SEC-007.5: massive clock_shift overflow raises PolicyError cleanly
        with pytest.raises(PolicyError, match="out of range"):
            core.plan_needs_date_resolution(
                NeedsDateFilter(item_ids=[items["old_inh.jpg"]]),
                NeedsDateResolution(action="clock_shift", value="+99999999999d"),
            )

        # CODE-003: confirm_existing on inherited_raw writes date into JPEG EXIF via Staged Write!
        p_inh = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[items["old_inh.jpg"]]),
            NeedsDateResolution(action="confirm_existing"),
        )
        assert p_inh.archive_actions[0].requires_staged_write is True
        assert p_inh.archive_actions[0].date_source == "inherited_raw"
        core.execute_plan(p_inh.plan_token)
        arc_inh = (
            cfg.archive_root / "2024" / "04 Квітень" / "2024-04-05" / "2024-04-05 (07-08-09).jpg"
        )
        assert arc_inh.exists()
        inh_tags, _ = core.exiftool.read_tags_batch([arc_inh])
        assert inh_tags[arc_inh]["ExifIFD:DateTimeOriginal"] == "2024:04:05 07:08:09"

        # Truth table for RAW no-xmp vs RAW with-xmp vs AVI
        p_raw_no = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[items["raw_noxmp.dng"]]),
            NeedsDateResolution(action="confirm_existing"),
        )
        assert p_raw_no.archive_actions[0].requires_staged_write is False

        p_raw_x = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[items["raw_withxmp.dng"]]),
            NeedsDateResolution(action="confirm_existing"),
        )
        assert p_raw_x.archive_actions[0].requires_staged_write is True

        p_avi = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[items["2026-02-01 (10-00-00).avi"]]),
            NeedsDateResolution(action="confirm_existing"),
        )
        assert p_avi.archive_actions[0].requires_staged_write is True

        # SPEC-008.1 + SPEC-008.2: year_approx floor >= 2008-01-01 09:00:00 + PNG warning
        core.db.upsert_folder_cursor_monotonic("2008", "2008-01-01", "08:59:50", 0)
        p_y1 = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[items["yr1.png"], items["yr2.jpg"]]),
            NeedsDateResolution(action="assign_approx", value="2008"),
        )
        assert any(w.code == "dec030_potential_xmp_fallback" for w in p_y1.warnings)
        y1_map = {Path(a.source_path).name: a for a in p_y1.archive_actions}
        assert Path(y1_map["yr1.png"].target_path).name == "2008 (0001).png"
        assert "2008-01-01T09:00:00" in (y1_map["yr1.png"].resolved_timestamp or "")
        assert Path(y1_map["yr2.jpg"].target_path).name == "2008 (0002).jpg"
        assert "2008-01-01T09:00:10" in (y1_map["yr2.jpg"].resolved_timestamp or "")
        core.execute_plan(p_y1.plan_token)

        p_y2 = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[items["yr3.jpg"]]),
            NeedsDateResolution(action="assign_approx", value="2008"),
        )
        assert Path(p_y2.archive_actions[0].target_path).name == "2008 (0003).jpg"
        assert "2008-01-01T09:00:20" in (p_y2.archive_actions[0].resolved_timestamp or "")
