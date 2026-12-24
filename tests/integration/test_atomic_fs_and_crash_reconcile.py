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
from photo_library_agent.errors import ConflictAbortError, VolumeIOError
from photo_library_agent.pipeline.crash_reconcile import (
    CrashReconcileService,
    unlink_orphan_target_if_owned,
)
from photo_library_agent.pipeline.stage8_execute import StagingTxManager
from photo_library_agent.tools.exiftool_adapter import (
    ExifToolBatchAdapter,
    ExifToolCorruptedFileError,
    ExifToolUnsupportedTagError,
)
from photo_library_agent.tools.fs_tx import AtomicFS, ReadOnlyArchiveFS
from tests.fixtures.synthetic import (
    make_workspace_config,
    write_synthetic_dng,
    write_synthetic_jpeg,
    write_synthetic_png,
    write_synthetic_xmp,
)

pytestmark = pytest.mark.integration


def _scope_for(*paths: Path, root_kind: str = "inbox") -> list[ScopedFileSnapshot]:
    snaps: list[ScopedFileSnapshot] = []
    for p in paths:
        st = p.lstat()
        snaps.append(
            ScopedFileSnapshot(
                path=str(p),
                normalized_key=normalize_nfc_casefold(str(p)),
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                scope_root="needs_date" if root_kind == "needs_date" else "inbox",
            )
        )
    return snaps


def test_readonly_archive_fs_handles_ukrainian_nfd_nfc_and_skips_symlinks(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path)
    nfd_folder = unicodedata.normalize("NFD", "12 Грудень")
    photo = write_synthetic_jpeg(cfg.archive_root / "2026" / nfd_folder / "2026-12-01.jpg")
    (cfg.archive_root / ".DS_Store").write_bytes(b"junk")
    (cfg.archive_root / "broken_symlink.jpg").symlink_to(tmp_path / "missing_target.jpg")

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


def test_unlink_orphan_refuses_unowned_external_file_with_identical_sha256(tmp_path: Path) -> None:
    src = tmp_path / "src.jpg"
    external_existing = tmp_path / "archive_existing.jpg"
    payload = b"exact-same-bytes-different-inode"
    src.write_bytes(payload)
    external_existing.write_bytes(payload)
    sha = AtomicFS.sha256_file(src)

    # Same volume, different inode -> MUST refuse to unlink pre-existing file
    assert not unlink_orphan_target_if_owned(external_existing, src, sha)
    assert external_existing.exists()

    # Cross-volume EXDEV simulation via .__agent_<32hex>.partial witness -> unlinks safely
    witness_dst = tmp_path / "exdev_placed.jpg"
    partial_witness = tmp_path / f".__agent_{'a' * 32}.partial"
    partial_witness.write_bytes(payload)
    os.link(partial_witness, witness_dst)
    assert unlink_orphan_target_if_owned(witness_dst, tmp_path / "missing_other_vol.jpg", sha)
    assert not witness_dst.exists()


def test_crash_reconcile_steps_0_to_3_and_arch014(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path)
    with LibraryDB(cfg.db_path) as db:
        now = utc_now_iso()

        # Step 0: PLANNED row pruned, lingering EXECUTING plan -> ABORTED, NEEDS_DATE preserved
        stale_plan = DryRunPlan(
            plan_token="exec-plan-1",
            created_at=datetime.now(UTC),
            expires_at=datetime.now(UTC) + timedelta(hours=24),
            index_version=0,
            mode="INBOX",
        )
        db.save_dry_run_plan(stale_plan)
        db.transition_plan_status("exec-plan-1", "PENDING", "EXECUTING")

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

        # Step 1b with month_approx updates folder_cursors monotonically on completion
        src_approx = write_synthetic_jpeg(cfg.inbox_dir / "scan_01.jpg")
        staged_approx = cfg.tmp_staging_dir / "staged-approx.jpg"
        AtomicFS.copy_to_staged(src_approx, staged_approx)
        target_approx = cfg.archive_root / "2009" / "07 Липень" / "2009-07 (0021).jpg"
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="staged-approx",
                item_type="MEDIA",
                source_path=str(src_approx),
                current_path=str(src_approx),
                staged_tmp_path=str(staged_approx),
                target_path=str(target_approx),
                original_sha256=AtomicFS.sha256_file(src_approx),
                post_edit_sha256=AtomicFS.sha256_file(staged_approx),
                date_precision="month_approx",
                date_source="manual_approx",
                resolved_timestamp="2009-07-01T09:00:10+03:00",
                counter_seq=21,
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

        # Step 2: STANDALONE_XMP with prior_execution_state=None -> deletes row on rollback
        standalone_xmp = write_synthetic_xmp(cfg.inbox_dir / "orphan.xmp")
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="pre-xmp-1",
                item_type="STANDALONE_XMP",
                source_path=str(standalone_xmp),
                current_path=str(standalone_xmp),
                target_path=str(cfg.review_bucket_dir("unsupported") / "orphan.xmp"),
                original_sha256=AtomicFS.sha256_file(standalone_xmp),
                execution_state="PRE_HASH_SAVED",
                planned_action="QUARANTINE",
                created_at=now,
                updated_at=now,
            )
        )

        # Step 3: Orphan temp vs user download.partial (DEC-044)
        cfg.tmp_staging_dir.mkdir(parents=True, exist_ok=True)
        orphan_tmp = cfg.tmp_staging_dir / "orphan.jpg"
        orphan_tmp.write_bytes(b"stale")
        agent_partial = cfg.archive_root / f".__agent_{'b' * 32}.partial"
        agent_partial.write_bytes(b"temp")
        user_partial = cfg.inbox_dir / "download.partial"
        user_partial.write_bytes(b"keep-user-file")

        report = CrashReconcileService(cfg, db).reconcile_all()
        assert report.pruned_planned_count == 1
        assert report.aborted_executing_plans == 1
        assert report.reconciled_staged_count == 2
        assert report.rolled_back_count == 2
        assert report.cleaned_tmp_count == 1
        assert report.cleaned_partial_count == 1

        stale_rec = db.get_dry_run_plan("exec-plan-1")
        assert stale_rec is not None and stale_rec.status == "ABORTED"

        assert target_media.exists() and target_xmp.exists()
        assert not src_media.exists() and not src_xmp.exists()
        arc_row = db.get_archive_item_by_path(
            "2026/12 Грудень/2026-12-01/2026-12-01 (19-02-11).jpg"
        )
        assert arc_row is not None and arc_row.xmp_sha256 is None

        assert target_approx.exists()
        cursor = db.get_folder_cursor("2009-07")
        assert cursor is not None and cursor.max_counter_seq == 21
        assert cursor.anchor_date == "2009-07-01" and cursor.anchor_time == "09:00:10"

        nd_row = db.get_staging_journal("pre-nd-1")
        assert nd_row is not None and nd_row.execution_state == "NEEDS_DATE"
        assert db.get_staging_journal("nd-keep") is not None
        assert db.get_staging_journal("pre-xmp-1") is None

        assert not orphan_tmp.exists() and not agent_partial.exists()
        assert user_partial.exists()


def test_crash_reconcile_aud002_orphan_unlink_and_conflict(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path)
    src = write_synthetic_jpeg(cfg.inbox_dir / "orig.jpg")
    xmp_src = write_synthetic_xmp(cfg.inbox_dir / "orig.jpg.xmp")
    target = cfg.archive_root / "2026" / "orig.jpg"
    xmp_target = cfg.archive_root / "2026" / "orig.jpg.xmp"
    AtomicFS.ensure_parent_dir(target)
    AtomicFS.link_no_overwrite(src, target)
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
        assert not target.exists()
        assert xmp_target.exists()
        assert src.exists() and xmp_src.exists()

        # Step 1a: STAGED_METADATA_WRITTEN mismatch cleans staged tmp and restores NEEDS_DATE
        nd_src = write_synthetic_jpeg(cfg.needs_date_dir / "staged_nd.jpg")
        staged_tmp = cfg.tmp_staging_dir / "staged-nd.jpg"
        AtomicFS.copy_to_staged(nd_src, staged_tmp)
        snap = RollbackSnapshot(current_path=str(nd_src))
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="aud002-staged-nd",
                item_type="MEDIA",
                source_path=str(cfg.inbox_dir / "staged_nd.jpg"),
                current_path=str(nd_src),
                staged_tmp_path=str(staged_tmp),
                target_path=str(xmp_target),  # points to mismatched external file
                original_sha256=AtomicFS.sha256_file(nd_src),
                post_edit_sha256=AtomicFS.sha256_file(staged_tmp),
                prior_execution_state="NEEDS_DATE",
                rollback_snapshot=snap.model_dump_json(),
                execution_state="STAGED_METADATA_WRITTEN",
                planned_action="ARCHIVE",
                created_at=now,
                updated_at=now,
            )
        )
        report2 = CrashReconcileService(cfg, db).reconcile_all()
        assert report2.rolled_back_count == 1
        assert not staged_tmp.exists()
        restored = db.get_staging_journal("aud002-staged-nd")
        assert restored is not None and restored.execution_state == "NEEDS_DATE"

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


def test_stage8_dec030_png_xmp_fallback_and_cleanup(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path)
    sub = cfg.inbox_dir / "nested_album"
    png_file = write_synthetic_png(sub / "edge.png")
    xmp_in = write_synthetic_xmp(sub / "edge.png.xmp", date_created="2020-01-01T00:00:00")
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
    junk_apple = sub / "._edge.png"
    junk_apple.write_bytes(b"appledouble")

    dst_png = cfg.archive_root / "2026" / "12 Грудень" / "2026-12-01" / "2026-12-01 (19-02-11).png"
    dst_xmp_discarded = cfg.review_bucket_dir("unsupported") / "edge.png.xmp"
    orig_png_sha = AtomicFS.sha256_file(png_file)
    orig_xmp_sha = AtomicFS.sha256_file(xmp_in)
    now = datetime.now(UTC)

    with LibraryDB(cfg.db_path) as db, ExifToolBatchAdapter() as et:
        from photo_library_agent.contracts import CleanupAction

        plan = DryRunPlan(
            plan_token=str(uuid.uuid4()),
            created_at=now,
            expires_at=now + timedelta(hours=24),
            index_version=0,
            mode="INBOX",
            source_scope=_scope_for(png_file, xmp_in),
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
                    file_size=png_file.stat().st_size,
                    date_precision="exact",
                    date_source="sidecar_xmp",
                    resolved_timestamp="2026-12-01T19:02:11+02:00",
                    requires_staged_write=True,
                )
            ],
            cleanup_actions=[CleanupAction(path=str(junk_apple))],
        )
        db.save_dry_run_plan(plan)
        db.transition_plan_status(plan.plan_token, "PENDING", "EXECUTING")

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
        assert res.unlinked_junk_count == 1
        assert not sub.exists()  # Empty subdir pruned post-execution
        assert dst_png.exists() and AtomicFS.sha256_file(dst_png) == orig_png_sha
        archived_xmp = dst_png.with_name(f"{dst_png.name}.xmp")
        assert archived_xmp.exists() and not dst_xmp_discarded.exists()
        assert et.read_tags(archived_xmp)["XMP-xmp:Rating"] == 5
        arc_row = db.get_archive_item_by_path(
            "2026/12 Грудень/2026-12-01/2026-12-01 (19-02-11).png"
        )
        assert arc_row is not None and arc_row.xmp_sha256 == AtomicFS.sha256_file(archived_xmp)


def test_stage8_aud003_same_plan_collision_and_raw_corrupt_xmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_workspace_config(tmp_path)
    # Archive action collides on filename with later review_action in _review/corrupted/
    arc_bad = write_synthetic_jpeg(cfg.inbox_dir / "sub1" / "shared.jpg")
    rev_corr = cfg.inbox_dir / "sub2" / "shared.jpg"
    rev_corr.parent.mkdir(parents=True)
    rev_corr.write_bytes(b"0-byte-ish-bad")
    sha_arc_bad = AtomicFS.sha256_file(arc_bad)
    now = datetime.now(UTC)

    with LibraryDB(cfg.db_path) as db, ExifToolBatchAdapter() as et:
        plan = DryRunPlan(
            plan_token=str(uuid.uuid4()),
            created_at=now,
            expires_at=now + timedelta(hours=24),
            index_version=0,
            mode="INBOX",
            source_scope=_scope_for(arc_bad, rev_corr),
            archive_actions=[
                PlannedAction(
                    item_id=str(uuid.uuid4()),
                    item_type="MEDIA",
                    source_path=str(arc_bad),
                    current_path=str(arc_bad),
                    target_path=str(cfg.archive_root / "2026" / "shared.jpg"),
                    planned_action="ARCHIVE",
                    original_sha256=sha_arc_bad,
                    file_size=arc_bad.stat().st_size,
                    date_precision="exact",
                    date_source="filename_parsed",
                    resolved_timestamp="2026-12-01T19:02:11+02:00",
                    requires_staged_write=True,
                )
            ],
            review_actions=[
                PlannedAction(
                    item_id=str(uuid.uuid4()),
                    item_type="MEDIA",
                    source_path=str(rev_corr),
                    current_path=str(rev_corr),
                    target_path=str(cfg.review_bucket_dir("corrupted") / "shared.jpg"),
                    planned_action="QUARANTINE",
                    review_bucket="corrupted",
                    original_sha256=AtomicFS.sha256_file(rev_corr),
                    file_size=rev_corr.stat().st_size,
                )
            ],
        )
        db.save_dry_run_plan(plan)
        db.transition_plan_status(plan.plan_token, "PENDING", "EXECUTING")

        def fail_corrupt(*args: object, **kwargs: object) -> None:
            raise ExifToolCorruptedFileError("Corrupted JPEG")

        monkeypatch.setattr(et, "write_tags_staged", fail_corrupt)
        res = StagingTxManager(cfg, db, et).execute(plan)
        assert res.status == "PARTIAL_ERROR_ISOLATED"
        assert res.error_isolated_count == 1
        assert res.quarantined_count == 2
        assert (cfg.review_bucket_dir("corrupted") / "shared.jpg").exists()
        disambiguated = cfg.review_bucket_dir("corrupted") / f"shared__{sha_arc_bad[:6]}.jpg"
        assert disambiguated.exists()
        assert AtomicFS.sha256_file(disambiguated) == sha_arc_bad

    # Also verify non-mutated RAW Staged Write isolates corrupt .xmp without crashing Stage 8
    raw_file = cfg.inbox_dir / "shot.nef"
    raw_file.write_bytes(b"II*\x00\x08\x00\x00\x00")
    bad_xmp = cfg.inbox_dir / "shot.nef.xmp"
    bad_xmp.write_text("<x:xmpmeta><broken>", encoding="utf-8")
    with LibraryDB(cfg.db_path) as db, ExifToolBatchAdapter() as et:
        plan2 = DryRunPlan(
            plan_token=str(uuid.uuid4()),
            created_at=now,
            expires_at=now + timedelta(hours=24),
            index_version=0,
            mode="INBOX",
            source_scope=_scope_for(raw_file, bad_xmp),
            archive_actions=[
                PlannedAction(
                    item_id=str(uuid.uuid4()),
                    item_type="MEDIA",
                    source_path=str(raw_file),
                    current_path=str(raw_file),
                    target_path=str(cfg.archive_root / "2026" / "shot.nef"),
                    xmp_source_path=str(bad_xmp),
                    xmp_target_path=str(cfg.archive_root / "2026" / "shot.nef.xmp"),
                    planned_action="ARCHIVE",
                    original_sha256=AtomicFS.sha256_file(raw_file),
                    original_xmp_sha256=AtomicFS.sha256_file(bad_xmp),
                    file_size=raw_file.stat().st_size,
                    date_precision="exact",
                    date_source="filename_parsed",
                    resolved_timestamp="2026-12-01T19:02:11+02:00",
                    requires_staged_write=True,
                )
            ],
        )
        db.save_dry_run_plan(plan2)
        db.transition_plan_status(plan2.plan_token, "PENDING", "EXECUTING")
        res2 = StagingTxManager(cfg, db, et).execute(plan2)
        assert res2.status == "PARTIAL_ERROR_ISOLATED"
        assert res2.error_isolated_count == 1
        assert (cfg.review_bucket_dir("corrupted") / "shot.nef").exists()


def test_stage8_dec037_xmp_abort_cleans_orphan_and_preserves_needs_date_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_workspace_config(tmp_path)
    nd_media = write_synthetic_jpeg(cfg.needs_date_dir / "nd_item.jpg")
    nd_xmp = write_synthetic_xmp(cfg.needs_date_dir / "nd_item.jpg.xmp")
    target_media = cfg.archive_root / "2026" / "nd_item.jpg"
    target_xmp = cfg.archive_root / "2026" / "nd_item.jpg.xmp"
    item_id = str(uuid.uuid4())
    now_dt = datetime.now(UTC)
    now_iso = utc_now_iso()

    with LibraryDB(cfg.db_path) as db, ExifToolBatchAdapter() as et:
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id=item_id,
                item_type="MEDIA",
                source_path=str(cfg.inbox_dir / "nd_item.jpg"),
                current_path=str(nd_media),
                xmp_source_path=str(nd_xmp),
                original_sha256=AtomicFS.sha256_file(nd_media),
                original_xmp_sha256=AtomicFS.sha256_file(nd_xmp),
                execution_state="NEEDS_DATE",
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
        plan = DryRunPlan(
            plan_token=str(uuid.uuid4()),
            created_at=now_dt,
            expires_at=now_dt + timedelta(hours=24),
            index_version=0,
            mode="NEEDS_DATE_REENTRY",
            source_scope=_scope_for(nd_media, nd_xmp, root_kind="needs_date"),
            archive_actions=[
                PlannedAction(
                    item_id=item_id,
                    item_type="MEDIA",
                    source_path=str(cfg.inbox_dir / "nd_item.jpg"),
                    current_path=str(nd_media),
                    target_path=str(target_media),
                    xmp_source_path=str(nd_xmp),
                    xmp_target_path=str(target_xmp),
                    planned_action="ARCHIVE",
                    original_sha256=AtomicFS.sha256_file(nd_media),
                    original_xmp_sha256=AtomicFS.sha256_file(nd_xmp),
                    file_size=nd_media.stat().st_size,
                    date_precision="exact",
                    date_source="manual_exact",
                    resolved_timestamp="2026-12-01T19:02:11+02:00",
                    requires_staged_write=False,
                )
            ],
        )
        db.save_dry_run_plan(plan)
        db.transition_plan_status(plan.plan_token, "PENDING", "EXECUTING")

        # Simulate race: target_xmp appears AFTER target_media placed
        real_link = AtomicFS.link_no_overwrite

        def race_xmp_link(src: Path, dst: Path, *, keep_exdev_partial: bool = False) -> Path | None:
            if dst == target_xmp:
                raise FileExistsError(f"Race collision on {dst}")
            return real_link(src, dst, keep_exdev_partial=keep_exdev_partial)

        monkeypatch.setattr(AtomicFS, "link_no_overwrite", staticmethod(race_xmp_link))
        with pytest.raises(ConflictAbortError):
            StagingTxManager(cfg, db, et).execute(plan)

        # Orphan target_media was unlinked, plan marked ABORTED, sources intact
        assert not target_media.exists()
        assert nd_media.exists() and nd_xmp.exists()
        plan_rec = db.get_dry_run_plan(plan.plan_token)
        assert plan_rec is not None and plan_rec.status == "ABORTED"

        # Subsequent Crash-Reconcile cleanly restores NEEDS_DATE row from rollback_snapshot
        monkeypatch.undo()
        rec_report = CrashReconcileService(cfg, db).reconcile_all()
        assert rec_report.rolled_back_count == 1
        restored = db.get_staging_journal(item_id)
        assert restored is not None and restored.execution_state == "NEEDS_DATE"

    # Also verify VolumeIOError marks plan ABORTED cleanly
    with LibraryDB(cfg.db_path) as db, ExifToolBatchAdapter() as et:
        plan_io = DryRunPlan(
            plan_token=str(uuid.uuid4()),
            created_at=now_dt,
            expires_at=now_dt + timedelta(hours=24),
            index_version=0,
            mode="INBOX",
            source_scope=[],
            archive_actions=[
                PlannedAction(
                    item_id="missing-reentry-item",
                    item_type="MEDIA",
                    source_path=str(cfg.inbox_dir / "x.jpg"),
                    current_path=str(nd_media),
                    target_path=str(target_media),
                    planned_action="ARCHIVE",
                    original_sha256="a" * 64,
                )
            ],
        )
        db.save_dry_run_plan(plan_io)
        db.transition_plan_status(plan_io.plan_token, "PENDING", "EXECUTING")

        def raise_enospc(*args: object, **kwargs: object) -> None:
            raise VolumeIOError("ENOSPC")

        monkeypatch.setattr(AtomicFS, "link_no_overwrite", staticmethod(raise_enospc))
        with pytest.raises(VolumeIOError):
            StagingTxManager(cfg, db, et).execute(plan_io)
        rec_io = db.get_dry_run_plan(plan_io.plan_token)
        assert rec_io is not None and rec_io.status == "ABORTED"


def test_crash_reconcile_exdev_step1b_cleanup_staged_copy_tamper_and_ds_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_workspace_config(tmp_path)
    src_dng = write_synthetic_dng(cfg.inbox_dir / "ex.dng")
    src_xmp = write_synthetic_xmp(cfg.inbox_dir / "ex.dng.xmp")
    staged_xmp = cfg.tmp_staging_dir / "exdev-1.dng.xmp"
    AtomicFS.copy_to_staged(src_xmp, staged_xmp)
    dst_dng = cfg.archive_root / "2026" / "ex.dng"
    dst_xmp = cfg.archive_root / "2026" / "ex.dng.xmp"
    now_iso = utc_now_iso()

    real_os_link = os.link

    def exdev_across_roots(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if Path(src).parent != Path(dst).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        real_os_link(src, dst)

    # 1. Step 1b XMP FileExistsError rollback must clean both orphan target AND EXDEV .partial!
    AtomicFS.ensure_parent_dir(dst_xmp)
    dst_xmp.write_text("<x:xmpmeta>external</x:xmpmeta>", encoding="utf-8")
    with LibraryDB(cfg.db_path) as db:
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="exdev-rollback",
                item_type="MEDIA",
                source_path=str(src_dng),
                current_path=str(src_dng),
                staged_xmp_tmp_path=str(staged_xmp),
                target_path=str(dst_dng),
                xmp_source_path=str(src_xmp),
                xmp_target_path=str(dst_xmp),
                original_sha256=AtomicFS.sha256_file(src_dng),
                original_xmp_sha256=AtomicFS.sha256_file(src_xmp),
                post_edit_xmp_sha256=AtomicFS.sha256_file(staged_xmp),
                execution_state="STAGED_METADATA_WRITTEN",
                planned_action="ARCHIVE",
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
        monkeypatch.setattr(os, "link", exdev_across_roots)
        rep_rb = CrashReconcileService(cfg, db).reconcile_all()
        monkeypatch.undo()
        assert rep_rb.rolled_back_count == 1
        assert not dst_dng.exists()
        assert not list(dst_dng.parent.glob(".__agent_*.partial"))
        assert src_dng.exists() and src_xmp.exists()

    # 2. Step 1b happy EXDEV recovery cleans EXDEV .partial witness after placement + unlink!
    dst_xmp.unlink()
    AtomicFS.copy_to_staged(src_xmp, staged_xmp)
    with LibraryDB(cfg.db_path) as db:
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="exdev-commit",
                item_type="MEDIA",
                source_path=str(src_dng),
                current_path=str(src_dng),
                staged_xmp_tmp_path=str(staged_xmp),
                target_path=str(dst_dng),
                xmp_source_path=str(src_xmp),
                xmp_target_path=str(dst_xmp),
                original_sha256=AtomicFS.sha256_file(src_dng),
                original_xmp_sha256=AtomicFS.sha256_file(src_xmp),
                post_edit_xmp_sha256=AtomicFS.sha256_file(staged_xmp),
                execution_state="STAGED_METADATA_WRITTEN",
                planned_action="ARCHIVE",
                created_at=now_iso,
                updated_at=now_iso,
            )
        )
        monkeypatch.setattr(os, "link", exdev_across_roots)
        rep_ok = CrashReconcileService(cfg, db).reconcile_all()
        monkeypatch.undo()
        assert rep_ok.reconciled_staged_count == 1
        assert dst_dng.exists() and dst_xmp.exists()
        assert not list(dst_dng.parent.glob(".__agent_*.partial"))
        assert not src_dng.exists() and not src_xmp.exists()

    # 3. SEC-007.4: copy_to_staged hash mismatch aborts cleanly; .DS_Store dir in _inbox ignored
    tamper_jpg = write_synthetic_jpeg(cfg.inbox_dir / "tamper.jpg", size=(10, 10))
    ds_dir = cfg.inbox_dir / ".DS_Store"
    ds_dir.mkdir(parents=True, exist_ok=True)
    (ds_dir / "keep.txt").write_text("non-empty-dir", encoding="utf-8")
    now_dt = datetime.now(UTC)
    from photo_library_agent.contracts import CleanupAction

    with LibraryDB(cfg.db_path) as db, ExifToolBatchAdapter() as et:
        item_t = str(uuid.uuid4())
        plan_t = DryRunPlan(
            plan_token=str(uuid.uuid4()),
            created_at=now_dt,
            expires_at=now_dt + timedelta(hours=24),
            index_version=0,
            mode="INBOX",
            source_scope=_scope_for(tamper_jpg),
            archive_actions=[
                PlannedAction(
                    item_id=item_t,
                    item_type="MEDIA",
                    source_path=str(tamper_jpg),
                    current_path=str(tamper_jpg),
                    target_path=str(cfg.archive_root / "2026" / "tamper.jpg"),
                    planned_action="ARCHIVE",
                    original_sha256="0" * 64,
                    file_size=tamper_jpg.stat().st_size,
                    date_precision="exact",
                    date_source="filename_parsed",
                    resolved_timestamp="2026-12-01T10:00:00+02:00",
                    requires_staged_write=True,
                )
            ],
        )
        db.save_dry_run_plan(plan_t)
        db.transition_plan_status(plan_t.plan_token, "PENDING", "EXECUTING")
        with pytest.raises(ConflictAbortError, match="Source changed before staged copy"):
            StagingTxManager(cfg, db, et).execute(plan_t)
        assert not (cfg.tmp_staging_dir / f"{item_t}.jpg").exists()

        # Empty plan with CleanupAction pointing to .DS_Store directory skips without crashing
        plan_ds = DryRunPlan(
            plan_token=str(uuid.uuid4()),
            created_at=now_dt,
            expires_at=now_dt + timedelta(hours=24),
            index_version=0,
            mode="INBOX",
            source_scope=[],
            cleanup_actions=[CleanupAction(path=str(ds_dir))],
        )
        db.save_dry_run_plan(plan_ds)
        db.transition_plan_status(plan_ds.plan_token, "PENDING", "EXECUTING")
        res_ds = StagingTxManager(cfg, db, et).execute(plan_ds)
        assert res_ds.unlinked_junk_count == 0
        assert ds_dir.is_dir()
