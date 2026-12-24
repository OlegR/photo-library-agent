"""UC-10 Read-Only Archive Indexer, Monotonic Cursors & XMP Binding tests (EVALS §2.1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from photo_library_agent.core import PhotoLibraryCore
from photo_library_agent.errors import ExternalToolError
from photo_library_agent.tools.fs_tx import AtomicFS
from tests.fixtures.synthetic import (
    make_workspace_config,
    write_synthetic_avi,
    write_synthetic_dng,
    write_synthetic_jpeg,
    write_synthetic_xmp,
)


def test_archive_indexer_canonical_legacy_xmp_corrupt_and_monotonic_cursors(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    # 1. Canonical exact photo + paired legacy/raw .xmp
    canon_jpg = (
        cfg.archive_root / "2026" / "12 Грудень" / "2026-12-01" / "2026-12-01 (19-02-11).jpg"
    )
    write_synthetic_jpeg(canon_jpg, tags={"EXIF:DateTimeOriginal": "2026:12:01 19:02:11"})

    canon_dng = (
        cfg.archive_root / "2026" / "12 Грудень" / "2026-12-02" / "2026-12-02 (10-00-00).dng"
    )
    write_synthetic_dng(canon_dng, tags={"EXIF:DateTimeOriginal": "2026:12:02 10:00:00"})
    canon_dng_xmp = write_synthetic_xmp(canon_dng.with_name("2026-12-02 (10-00-00).dng.xmp"))

    # 2. Legacy unparsed folder
    legacy_jpg = cfg.archive_root / "Old_Album" / "scan_01.jpg"
    write_synthetic_jpeg(legacy_jpg, size=(10, 10))

    # 3. month_approx folder cursors test:
    # - valid in-range EXIF 2009-07-05 14:00:00 on (0005)
    # - corrupt bogus 2025 EXIF inside 2009-07/ (must reserve 0010 seq, NOT move anchor to 2025!)
    # - NULL EXIF 2009-07 (0020).avi (must reserve 0020!)
    m05 = cfg.archive_root / "2009" / "07 Липень" / "2009-07 (0005).jpg"
    write_synthetic_jpeg(m05, size=(12, 10), tags={"EXIF:DateTimeOriginal": "2009:07:05 14:00:00"})
    m10 = cfg.archive_root / "2009" / "07 Липень" / "2009-07 (0010).jpg"
    write_synthetic_jpeg(m10, size=(14, 10), tags={"EXIF:DateTimeOriginal": "2025:01:01 12:00:00"})
    m20 = cfg.archive_root / "2009" / "07 Липень" / "2009-07 (0020).avi"
    write_synthetic_avi(m20)

    # 4. Corrupted unreadable photo inside archive -> logs corrupt_logged without aborting!
    corrupt_arc = (
        cfg.archive_root / "2026" / "12 Грудень" / "2026-12-03" / "2026-12-03 (08-00-00).jpg"
    )
    corrupt_arc.parent.mkdir(parents=True, exist_ok=True)
    corrupt_arc.write_bytes(b"not-a-valid-jpeg-payload")

    # 5. Self-contained ingest with discarded .xmp -> archive_items.xmp_sha256 MUST BE NULL!
    inc_jpg = write_synthetic_jpeg(
        cfg.inbox_dir / "self_xmp.jpg",
        size=(16, 10),
        tags={"EXIF:DateTimeOriginal": "2026:12-04 11:00:00".replace("-", ":")},
    )
    write_synthetic_xmp(cfg.inbox_dir / "self_xmp.jpg.xmp")

    with PhotoLibraryCore(cfg) as core:
        stats1 = core.index_archive()
        assert stats1.total_files == 7
        assert stats1.new_indexed == 6
        assert stats1.corrupt_logged == 1

        row_exact = core.db.get_archive_item_by_path(
            "2026/12 Грудень/2026-12-01/2026-12-01 (19-02-11).jpg"
        )
        assert row_exact is not None and row_exact.date_precision == "exact"
        assert row_exact.pixel_hash is not None

        row_dng = core.db.get_archive_item_by_path(
            "2026/12 Грудень/2026-12-02/2026-12-02 (10-00-00).dng"
        )
        assert row_dng is not None and row_dng.xmp_sha256 == AtomicFS.sha256_file(canon_dng_xmp)

        row_legacy = core.db.get_archive_item_by_path("Old_Album/scan_01.jpg")
        assert row_legacy is not None and row_legacy.date_precision == "legacy_unparsed"

        row_corrupt = core.db.get_archive_item_by_path(
            "2026/12 Грудень/2026-12-03/2026-12-03 (08-00-00).jpg"
        )
        assert row_corrupt is not None and row_corrupt.is_unreadable is True

        cursor = core.db.get_folder_cursor("2009-07")
        assert cursor is not None
        assert cursor.max_counter_seq == 20
        assert cursor.anchor_date == "2009-07-05"
        assert cursor.anchor_time == "14:00:00"

        # Incremental rescan skips all 7 unchanged files without advancing index_version!
        stats2 = core.index_archive()
        assert stats2.skipped_unchanged == 7
        assert stats2.new_indexed == 0
        assert stats2.index_version == stats1.index_version

        # External deletion of m20 must NOT roll folder_cursors.max_counter_seq backward!
        m20.unlink()
        stats3 = core.index_archive()
        assert stats3.pruned_deleted == 1
        cursor_after = core.db.get_folder_cursor("2009-07")
        assert cursor_after is not None and cursor_after.max_counter_seq == 20

        # Ingest self-contained JPEG with .xmp -> xmp discarded, archive xmp_sha256 IS NULL!
        plan_in = core.plan_inbox_ingest()
        core.execute_plan(plan_in.plan_token)
        row_self = core.db.get_archive_item_by_path(
            "2026/12 Грудень/2026-12-04/2026-12-04 (11-00-00).jpg"
        )
        assert row_self is not None and row_self.xmp_sha256 is None
        assert (cfg.review_bucket_dir("unsupported") / f"{inc_jpg.name}.xmp").exists()


def test_archive_indexer_year_approx_provenance_and_exiftool_error_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    y03 = cfg.archive_root / "2008" / "2008 (0003).jpg"
    write_synthetic_jpeg(y03, size=(12, 10), tags={"EXIF:DateTimeOriginal": "2008:06:15 12:00:00"})

    # File with manual_exact / filename_parsed provenance already stored in DB + newly added .xmp
    keep_rel = "2026/12 Грудень/2026-12-01/2026-12-01 (19-02-11).dng"
    keep_dng = cfg.archive_root / keep_rel
    write_synthetic_dng(keep_dng, tags={"EXIF:DateTimeOriginal": "2026:12:01 19:02:11"})

    with PhotoLibraryCore(cfg) as core:
        s1 = core.index_archive()
        assert s1.new_indexed == 2
        y_cur = core.db.get_folder_cursor("2008")
        assert y_cur is not None and y_cur.max_counter_seq == 3
        assert y_cur.anchor_date == "2008-06-15"

        # Simulate ingested filename_parsed + manual_exact provenance -> rescan after update
        dng_row = core.db.get_archive_item_by_path(keep_rel)
        assert dng_row is not None
        with core.db.transaction():
            core.db.upsert_archive_item(
                dng_row.model_copy(
                    update={
                        "date_precision": "filename_parsed",
                        "date_source": "manual_exact",
                        "size": 0,
                    }
                )
            )
        s2 = core.index_archive()
        assert s2.new_indexed == 1
        dng_after = core.db.get_archive_item_by_path(keep_rel)
        assert dng_after is not None
        assert dng_after.date_precision == "filename_parsed"
        assert dng_after.date_source == "manual_exact"

        # Fatal ExternalToolError from exiftool MUST abort index_archive (SPEC-005 / CODE-007.2)
        new_jpg = (
            cfg.archive_root / "2026" / "12 Грудень" / "2026-12-05" / "2026-12-05 (10-00-00).jpg"
        )
        write_synthetic_jpeg(new_jpg, size=(10, 10))

        def fail_batch(
            *args: object, **kwargs: object
        ) -> tuple[dict[Path, dict[str, object]], dict[Path, Exception]]:
            raise ExternalToolError("exiftool died unexpectedly")

        monkeypatch.setattr(core.exiftool, "read_tags_batch", fail_batch)
        with pytest.raises(ExternalToolError, match="exiftool died"):
            core.index_archive()
