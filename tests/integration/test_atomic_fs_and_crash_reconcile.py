"""Integration tests for ReadOnlyArchiveFS, AtomicFS, Stage 8, and Crash-Reconcile."""

from __future__ import annotations

import errno
import os
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from photo_library_agent.contracts import (
    DryRunPlan,
    PlannedAction,
    RollbackSnapshot,
    ScopedFileSnapshot,
    StagingJournalRecord,
    normalize_nfc_casefold,
)
from photo_library_agent.db import LibraryDB
from photo_library_agent.db.store import utc_now_iso
from photo_library_agent.errors import ConflictAbortError
from photo_library_agent.pipeline.crash_reconcile import CrashReconcileService
from photo_library_agent.pipeline.stage8_execute import StagingTxManager
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.fs_tx import AtomicFS, ReadOnlyArchiveFS
from tests.fixtures.synthetic import (
    make_workspace_config,
    write_synthetic_jpeg,
    write_synthetic_png,
    write_synthetic_xmp,
)

pytestmark = pytest.mark.integration


def test_readonly_archive_fs_handles_ukrainian_nfd_nfc(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path)
    nfd_folder = unicodedata.normalize("NFD", "12 Грудень")
    photo = write_synthetic_jpeg(cfg.archive_root / "2026" / nfd_folder / "2026-12-01.jpg")
    (cfg.archive_root / ".DS_Store").write_bytes(b"junk")

    ro_fs = ReadOnlyArchiveFS(cfg.archive_root)
    items = list(ro_fs.walk_archive())
    assert len(items) == 1
    rel_posix, abs_p, _st = items[0]
    assert rel_posix == unicodedata.normalize("NFC", "2026/12 Грудень/2026-12-01.jpg")
    assert abs_p.resolve() == photo.resolve()
    assert ro_fs.sha256_file(rel_posix) == AtomicFS.sha256_file(photo)


def test_atomic_fs_exdev_partial_and_dec037_no_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "src.jpg"
    dst = tmp_path / "dst.jpg"
    src.write_bytes(b"original-media-bytes")

    real_link = os.link
    calls = {"count": 0}

    def fake_exdev_link(a: Path, b: Path) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_link(a, b)

    monkeypatch.setattr(os, "link", fake_exdev_link)
    AtomicFS.move_no_overwrite(src, dst)
    assert dst.read_bytes() == b"original-media-bytes"
    assert not src.exists()
    assert list(tmp_path.glob(".__agent_*.partial")) == []

    # DEC-037: destination collision raises FileExistsError without overwriting
    src2 = tmp_path / "src2.jpg"
    src2.write_bytes(b"attacker-new-bytes")
    with pytest.raises(FileExistsError):
        AtomicFS.link_no_overwrite(src2, dst)
    assert dst.read_bytes() == b"original-media-bytes"


def test_crash_reconcile_steps_0_to_3_and_arch014(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path)
    with LibraryDB(cfg.db_path) as db:
        now = utc_now_iso()

        # Step 0: PLANNED row pruned, NEEDS_DATE row preserved
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="planned-1",
                item_type="MEDIA",
                source_path=str(cfg.inbox_dir / "p.jpg"),
                current_path=str(cfg.inbox_dir / "p.jpg"),
                original_sha256="a" * 64,
                execution_state="PLANNED",
                created_at=now,
                updated_at=now,
            )
        )
        nd_keep = write_synthetic_jpeg(cfg.needs_date_dir / "keep.jpg")
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="nd-keep",
                item_type="MEDIA",
                source_path=str(cfg.inbox_dir / "keep.jpg"),
                current_path=str(nd_keep),
                original_sha256=AtomicFS.sha256_file(nd_keep),
                execution_state="NEEDS_DATE",
                created_at=now,
                updated_at=now,
            )
        )

        # Step 1b: Crash during STAGED_METADATA_WRITTEN AFTER media moved, BEFORE XMP moved
        # (self-contained .jpg whose XMP routes to _review/unsupported/ -> xmp_sha256 is NULL)
        src_media = write_synthetic_jpeg(cfg.inbox_dir / "trip.jpg")
        src_xmp = write_synthetic_xmp(cfg.inbox_dir / "trip.jpg.xmp")
        staged_tmp = cfg.tmp_staging_dir / "staged-1.jpg"
        AtomicFS.copy_to_staged(src_media, staged_tmp)
        target_media = (
            cfg.archive_root / "2026" / "12 Грудень" / "2026-12-01" / "2026-12-01 (19-02-11).jpg"
        )
        AtomicFS.link_no_overwrite(staged_tmp, target_media)
        target_xmp = cfg.review_bucket_dir("unsupported") / "trip.jpg.xmp"
        post_sha = AtomicFS.sha256_file(staged_tmp)
        orig_sha = AtomicFS.sha256_file(src_media)
        orig_xmp_sha = AtomicFS.sha256_file(src_xmp)

        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="staged-1",
                item_type="MEDIA",
                source_path=str(src_media),
                current_path=str(src_media),
                staged_tmp_path=str(staged_tmp),
                target_path=str(target_media),
                xmp_source_path=str(src_xmp),
                xmp_target_path=str(target_xmp),
                media_target_placed=True,
                original_sha256=orig_sha,
                post_edit_sha256=post_sha,
                original_xmp_sha256=orig_xmp_sha,
                date_precision="exact",
                date_source="filename_parsed",
                resolved_timestamp="2026-12-01T19:02:11+02:00",
                execution_state="STAGED_METADATA_WRITTEN",
                planned_action="ARCHIVE",
                created_at=now,
                updated_at=now,
            )
        )

        # Step 2: PRE_HASH_SAVED for NEEDS_DATE item -> rollback via rollback_snapshot
        nd_reentry = write_synthetic_jpeg(cfg.needs_date_dir / "reentry.jpg")
        snap = RollbackSnapshot(
            current_path=str(nd_reentry),
            resolved_timestamp=None,
            date_precision=None,
            date_source=None,
        )
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="pre-nd-1",
                item_type="MEDIA",
                source_path=str(cfg.inbox_dir / "reentry.jpg"),
                current_path=str(nd_reentry),
                target_path=str(cfg.archive_root / "2026" / "missing.jpg"),
                original_sha256=AtomicFS.sha256_file(nd_reentry),
                prior_execution_state="NEEDS_DATE",
                rollback_snapshot=snap.model_dump_json(),
                execution_state="PRE_HASH_SAVED",
                planned_action="ARCHIVE",
                created_at=now,
                updated_at=now,
            )
        )

        # Step 3: Orphan temp vs user download.partial (DEC-044)
        cfg.tmp_staging_dir.mkdir(parents=True, exist_ok=True)
        orphan_tmp = cfg.tmp_staging_dir / "orphan.jpg"
        orphan_tmp.write_bytes(b"stale")
        agent_partial = cfg.archive_root / ".__agent_1234abcd.partial"
        agent_partial.write_bytes(b"temp")
        user_partial = cfg.inbox_dir / "download.partial"
        user_partial.write_bytes(b"keep-user-file")

        report = CrashReconcileService(cfg, db).reconcile_all()
        assert report.pruned_planned_count == 1
        assert report.reconciled_staged_count == 1
        assert report.rolled_back_count == 1
        assert report.cleaned_tmp_count == 1
        assert report.cleaned_partial_count == 1

        # Verify Step 1b outcome + ARCH-014 (XMP went to _review/unsupported -> xmp_sha256 is NULL)
        assert target_media.exists()
        assert target_xmp.exists()
        assert not src_media.exists()
        assert not src_xmp.exists()
        arc_row = db.get_archive_item_by_path(
            "2026/12 Грудень/2026-12-01/2026-12-01 (19-02-11).jpg"
        )
        assert arc_row is not None
        assert arc_row.xmp_sha256 is None

        # Verify Step 2 rollback preserved NEEDS_DATE item cleanly
        nd_row = db.get_staging_journal("pre-nd-1")
        assert nd_row is not None and nd_row.execution_state == "NEEDS_DATE"
        assert db.get_staging_journal("nd-keep") is not None

        # Verify Step 3 kept user download.partial
        assert not orphan_tmp.exists()
        assert not agent_partial.exists()
        assert user_partial.exists()


def test_crash_reconcile_aud002_orphan_unlink_and_conflict(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path)
    src = write_synthetic_jpeg(cfg.inbox_dir / "orig.jpg")
    xmp_src = write_synthetic_xmp(cfg.inbox_dir / "orig.jpg.xmp")
    target = cfg.archive_root / "2026" / "orig.jpg"
    xmp_target = cfg.archive_root / "2026" / "orig.jpg.xmp"
    AtomicFS.ensure_parent_dir(target)
    AtomicFS.link_no_overwrite(src, target)
    # External mismatched file at xmp_target (simulating DEC-037 mismatch crash)
    xmp_target.write_text("<x:xmpmeta>external</x:xmpmeta>", encoding="utf-8")

    with LibraryDB(cfg.db_path) as db:
        now = utc_now_iso()
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="aud002-1",
                item_type="MEDIA",
                source_path=str(src),
                current_path=str(src),
                target_path=str(target),
                xmp_source_path=str(xmp_src),
                xmp_target_path=str(xmp_target),
                media_target_placed=True,
                original_sha256=AtomicFS.sha256_file(src),
                original_xmp_sha256=AtomicFS.sha256_file(xmp_src),
                execution_state="PRE_HASH_SAVED",
                planned_action="ARCHIVE",
                created_at=now,
                updated_at=now,
            )
        )
        report = CrashReconcileService(cfg, db).reconcile_all()
        assert report.rolled_back_count == 1
        assert not target.exists()  # Orphan removed from ARCHIVE_ROOT!
        assert xmp_target.exists()  # Pre-existing external file preserved!
        assert src.exists() and xmp_src.exists()

        # Compromised source triggers ConflictAbortError
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="conflict-1",
                item_type="MEDIA",
                source_path=str(cfg.inbox_dir / "missing.jpg"),
                current_path=str(cfg.inbox_dir / "missing.jpg"),
                target_path=str(xmp_target),
                original_sha256="f" * 64,
                execution_state="PRE_HASH_SAVED",
                planned_action="ARCHIVE",
                created_at=now,
                updated_at=now,
            )
        )
        with pytest.raises(ConflictAbortError):
            CrashReconcileService(cfg, db).reconcile_all()


def test_stage8_dec030_png_xmp_fallback_and_dec037_abort(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path)
    png_file = write_synthetic_png(cfg.inbox_dir / "edge.png")
    xmp_in = write_synthetic_xmp(cfg.inbox_dir / "edge.png.xmp", date_created="2020-01-01T00:00:00")
    # Inject Rating tag to verify DEC-030 preserves existing incoming XMP tags
    xmp_in.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">\n'
        ' <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">\n'
        '  <rdf:Description rdf:about="" '
        'xmlns:xmp="http://ns.adobe.com/xap/1.0/" '
        'xmlns:photoshop="http://ns.adobe.com/photoshop/1.0/">\n'
        "   <xmp:Rating>5</xmp:Rating>\n"
        "  </rdf:Description>\n"
        " </rdf:RDF>\n"
        "</x:xmpmeta>\n",
        encoding="utf-8",
    )

    dst_png = cfg.archive_root / "2026" / "12 Грудень" / "2026-12-01" / "2026-12-01 (19-02-11).png"
    dst_xmp_discarded = cfg.review_bucket_dir("unsupported") / "edge.png.xmp"
    orig_png_sha = AtomicFS.sha256_file(png_file)
    orig_xmp_sha = AtomicFS.sha256_file(xmp_in)
    now = datetime.now(UTC)

    with LibraryDB(cfg.db_path) as db, ExifToolBatchAdapter() as et:
        st = png_file.stat()
        xst = xmp_in.stat()
        plan = DryRunPlan(
            plan_token=str(uuid.uuid4()),
            created_at=now,
            expires_at=now + timedelta(hours=24),
            index_version=0,
            mode="INBOX",
            source_scope=[
                ScopedFileSnapshot(
                    path=str(png_file),
                    normalized_key=normalize_nfc_casefold(str(png_file)),
                    size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                ),
                ScopedFileSnapshot(
                    path=str(xmp_in),
                    normalized_key=normalize_nfc_casefold(str(xmp_in)),
                    size=xst.st_size,
                    mtime_ns=xst.st_mtime_ns,
                ),
            ],
            archive_actions=[
                PlannedAction(
                    item_id=str(uuid.uuid4()),
                    item_type="MEDIA",
                    source_path=str(png_file),
                    current_path=str(png_file),
                    target_path=str(dst_png),
                    xmp_source_path=str(xmp_in),
                    xmp_target_path=str(dst_xmp_discarded),
                    planned_action="ARCHIVE",
                    original_sha256=orig_png_sha,
                    original_xmp_sha256=orig_xmp_sha,
                    file_size=st.st_size,
                    date_precision="exact",
                    date_source="sidecar_xmp",
                    resolved_timestamp="2026-12-01T19:02:11+02:00",
                    requires_staged_write=True,
                )
            ],
        )
        db.save_dry_run_plan(plan)
        db.transition_plan_status(plan.plan_token, "PENDING", "EXECUTING")

        # Simulate ExifToolUnsupportedTagError on .png internal write
        from photo_library_agent.tools.exiftool_adapter import ExifToolUnsupportedTagError

        real_write = et.write_tags_staged

        def mock_png_unsupported(
            staged_path: Path, tags: dict[str, str], *, is_xmp: bool = False
        ) -> None:
            if not is_xmp and staged_path.suffix.lower() == ".png":
                raise ExifToolUnsupportedTagError("Writing of PNG is not yet supported")
            real_write(staged_path, tags, is_xmp=is_xmp)

        et.write_tags_staged = mock_png_unsupported  # type: ignore[method-assign]
        res = StagingTxManager(cfg, db, et).execute(plan)
        assert res.status == "SUCCEEDED"
        assert res.archived_count == 1
        assert dst_png.exists()
        assert AtomicFS.sha256_file(dst_png) == orig_png_sha  # Media untouched!
        archived_xmp = dst_png.with_name(f"{dst_png.name}.xmp")
        assert archived_xmp.exists()
        assert not dst_xmp_discarded.exists()
        xmp_tags = et.read_tags(archived_xmp)
        assert xmp_tags["XMP-xmp:Rating"] == 5
        arc_row = db.get_archive_item_by_path(
            "2026/12 Грудень/2026-12-01/2026-12-01 (19-02-11).png"
        )
        assert arc_row is not None and arc_row.xmp_sha256 == AtomicFS.sha256_file(archived_xmp)
