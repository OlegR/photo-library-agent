"""Integration tests for M1.2 CR-001 (--use-mtime), CR-002 (CLI UX), and pHash backfill."""

from __future__ import annotations

import errno
import json
import os
import unicodedata
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from photo_library_agent.cli import app
from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    NeedsDateFilter,
    NeedsDateResolution,
    StagingJournalRecord,
)
from photo_library_agent.core import PhotoLibraryCore
from photo_library_agent.db import LibraryDB
from photo_library_agent.db.store import utc_now_iso
from photo_library_agent.errors import PolicyError, VolumeIOError
from photo_library_agent.pipeline.planner import filter_needs_date_items
from photo_library_agent.pipeline.stage1_hygiene import (
    PipelineCandidate,
    StagingDestinationAllocator,
)
from photo_library_agent.pipeline.stage4_companions import run_stage4_companions
from photo_library_agent.tools import media_decoder
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.fs_tx import AtomicFS
from photo_library_agent.tools.media_decoder import int64_to_uint64
from tests.fixtures.synthetic import (
    make_workspace_config,
    write_synthetic_avi,
    write_synthetic_dng,
    write_synthetic_jpeg,
    write_synthetic_png,
    write_synthetic_video_iso,
)

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    for var in (
        "PLA_PROFILE",
        "PLA_LIBRARY",
        "PLA_ARCHIVE_ROOT",
        "PLA_INCOMING",
        "PLA_STAGING_ROOT",
        "PLA_DATA_DIR",
    ):
        monkeypatch.delenv(var, raising=False)


def _test_uuid(label: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"photo-library-agent.{label}"))


def _seed_needs_date_file(
    cfg: RuntimeConfig,
    label: str,
    file_path: Path,
    *,
    mtime_epoch: float | None = None,
    reasons_json: str = '["missing_date"]',
) -> str:
    if mtime_epoch is not None:
        os.utime(file_path, (mtime_epoch, mtime_epoch))
    item_id = _test_uuid(label)
    sha = AtomicFS.sha256_file(file_path)
    with LibraryDB(cfg.db_path) as db:
        now = utc_now_iso()
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id=item_id,
                item_type="MEDIA",
                needs_date_batch_id="batch-cr001",
                source_path=str(cfg.inbox_dir / "trip" / file_path.name),
                current_path=str(file_path),
                file_size=file_path.stat().st_size,
                original_inbox_folder="trip",
                anomaly_reasons_json=reasons_json,
                original_sha256=sha,
                execution_state="NEEDS_DATE",
                created_at=now,
                updated_at=now,
            )
        )
    return item_id


def test_cr001_use_mtime_end_to_end_and_non_mutated_sidecar(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")
    target_dt = datetime(2024, 6, 15, 11, 20, 30, tzinfo=UTC)  # +02:00 => 13:20:30
    target_epoch = target_dt.timestamp()

    jpg = write_synthetic_jpeg(cfg.needs_date_dir / "msg_photo.jpg")
    png = write_synthetic_png(cfg.needs_date_dir / "shot.png")
    dng = write_synthetic_dng(cfg.needs_date_dir / "scan.dng")
    avi = write_synthetic_avi(cfg.needs_date_dir / "clip.avi")

    for idx, p in enumerate((jpg, png, dng, avi), start=1):
        _seed_needs_date_file(cfg, f"nd-{idx}", p, mtime_epoch=target_epoch + idx * 5)

    res = runner.invoke(
        app,
        [
            "--library",
            str(cfg.archive_root),
            "--incoming",
            str(cfg.staging_root),
            "--data-dir",
            str(cfg.data_dir),
            "needs-date",
            "resolve",
            "--batch-id",
            "batch-cr001",
            "--use-mtime",
            "--tz",
            "+02:00",
            "--yes",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["dry_run_plan"]["mode"] == "NEEDS_DATE_REENTRY"
    assert payload["execution_result"]["status"] == "SUCCEEDED"
    assert payload["execution_result"]["archived_count"] == 4
    for action in payload["dry_run_plan"]["archive_actions"]:
        assert action["date_precision"] == "exact"
        assert action["date_source"] == "manual_mtime"
        assert action["requires_staged_write"] is True

    archived_jpg = cfg.archive_root / "2024/06 Червень/2024-06-15/2024-06-15 (13-20-35).jpg"
    archived_png = cfg.archive_root / "2024/06 Червень/2024-06-15/2024-06-15 (13-20-40).png"
    archived_dng = cfg.archive_root / "2024/06 Червень/2024-06-15/2024-06-15 (13-20-45).dng"
    archived_dng_xmp = cfg.archive_root / "2024/06 Червень/2024-06-15/2024-06-15 (13-20-45).dng.xmp"
    archived_avi = cfg.archive_root / "2024/06 Червень/2024-06-15/2024-06-15 (13-20-50).avi"
    archived_avi_xmp = cfg.archive_root / "2024/06 Червень/2024-06-15/2024-06-15 (13-20-50).avi.xmp"

    assert archived_jpg.exists()
    assert archived_png.exists()
    assert archived_dng.exists() and archived_dng_xmp.exists()
    assert archived_avi.exists() and archived_avi_xmp.exists()

    with ExifToolBatchAdapter() as et:
        tags, errs = et.read_tags_batch(
            [archived_jpg, archived_png, archived_dng_xmp, archived_avi_xmp]
        )
        assert not errs
        assert tags[archived_jpg]["ExifIFD:DateTimeOriginal"] == "2024:06:15 13:20:35"
        assert tags[archived_png]["XMP-photoshop:DateCreated"] == "2024:06:15 13:20:40+02:00"
        assert tags[archived_dng_xmp]["XMP-photoshop:DateCreated"] == "2024:06:15 13:20:45+02:00"
        assert tags[archived_avi_xmp]["XMP-photoshop:DateCreated"] == "2024:06:15 13:20:50+02:00"

    with LibraryDB(cfg.db_path) as db:
        rows = {r.path: r for r in db.list_archive_items()}
        assert (
            rows["2024/06 Червень/2024-06-15/2024-06-15 (13-20-35).jpg"].date_source
            == "manual_mtime"
        )


def test_cr001_use_mtime_validation_guards_exdev_and_stage4_non_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")

    # 1. Programmatic non-empty value rejection for use_mtime and confirm_existing
    assert PolicyError in (PolicyError,)
    with PhotoLibraryCore(cfg) as core:
        with pytest.raises(PolicyError, match="does not accept a value"):
            core.plan_needs_date_resolution(
                NeedsDateFilter(),
                NeedsDateResolution(action="use_mtime", value="2026-01-01"),
            )
        with pytest.raises(PolicyError, match="does not accept a value"):
            core.plan_needs_date_resolution(
                NeedsDateFilter(),
                NeedsDateResolution(action="confirm_existing", value="extra"),
            )

    # 2. Epoch guards: st_mtime == 0, raw UTC 1970-01-01 (even shifted past midnight), 1904-01-01
    p_zero = write_synthetic_jpeg(cfg.needs_date_dir / "zero.jpg")
    id_zero = _seed_needs_date_file(cfg, "nd-zero", p_zero, mtime_epoch=0.0)
    with PhotoLibraryCore(cfg) as core, pytest.raises(PolicyError, match="1970"):
        core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[id_zero]),
            NeedsDateResolution(action="use_mtime"),
        )

    p_utc_1970_late = write_synthetic_jpeg(cfg.needs_date_dir / "utc_1970.jpg")
    raw_1970 = datetime(1970, 1, 1, 23, 30, 0, tzinfo=UTC).timestamp()
    id_1970 = _seed_needs_date_file(cfg, "nd-1970", p_utc_1970_late, mtime_epoch=raw_1970)
    with PhotoLibraryCore(cfg) as core, pytest.raises(PolicyError, match="1970"):
        core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[id_1970]),
            NeedsDateResolution(action="use_mtime"),
            batch_tz="+03:00",
        )

    p_1904 = write_synthetic_jpeg(cfg.needs_date_dir / "mac_1904.jpg")
    mac_1904 = datetime(1904, 1, 1, 12, 0, 0, tzinfo=UTC).timestamp()
    id_1904 = _seed_needs_date_file(cfg, "nd-1904", p_1904, mtime_epoch=mac_1904)
    with PhotoLibraryCore(cfg) as core, pytest.raises(PolicyError, match="1904"):
        core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[id_1904]),
            NeedsDateResolution(action="use_mtime"),
        )

    # 3. Future guard and pre-1995 confirmation guard
    p_future = write_synthetic_jpeg(cfg.needs_date_dir / "future.jpg")
    future_ts = (datetime.now(UTC) + timedelta(days=5)).timestamp()
    id_future = _seed_needs_date_file(cfg, "nd-future", p_future, mtime_epoch=future_ts)
    with PhotoLibraryCore(cfg) as core, pytest.raises(PolicyError, match="future"):
        core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[id_future]),
            NeedsDateResolution(action="use_mtime"),
        )

    p_1992 = write_synthetic_jpeg(cfg.needs_date_dir / "old1992.jpg")
    ts_1992 = datetime(1992, 5, 10, 12, 0, 0, tzinfo=UTC).timestamp()
    id_1992 = _seed_needs_date_file(cfg, "nd-1992", p_1992, mtime_epoch=ts_1992)
    with PhotoLibraryCore(cfg) as core:
        with pytest.raises(PolicyError, match="before 1995"):
            core.plan_needs_date_resolution(
                NeedsDateFilter(item_ids=[id_1992]),
                NeedsDateResolution(action="use_mtime", confirm_pre_1995=False),
            )
        plan_ok = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[id_1992]),
            NeedsDateResolution(action="use_mtime", confirm_pre_1995=True),
        )
        assert plan_ok.archive_actions[0].pre_1995_confirmed is True

    # 4. Out-of-range mtime in filter_needs_date_items surfaces 'out_of_range' without crashing
    real_fromts = datetime.fromtimestamp

    def _boom_fromts(val: float, *args: object, **kwargs: object) -> datetime:
        if int(val) == int(ts_1992):
            raise OverflowError("simulated out-of-range timestamp")
        return real_fromts(val, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(
        "photo_library_agent.pipeline.planner.datetime",
        type(
            "DT",
            (),
            {
                "fromtimestamp": staticmethod(_boom_fromts),
                "now": staticmethod(datetime.now),
            },
        ),
    )
    with LibraryDB(cfg.db_path) as db:
        listed = filter_needs_date_items(db, NeedsDateFilter(item_ids=[id_1992]))
        assert listed.items[0].candidate_hints["file_mtime"] == "out_of_range"

    # 5. Simulated EXDEV copy preserves st_atime_ns / st_mtime_ns
    src_file = tmp_path / "exdev_src.jpg"
    write_synthetic_jpeg(src_file)
    exact_ns = int(datetime(2023, 8, 19, 9, 15, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
    os.utime(src_file, ns=(exact_ns, exact_ns))
    dst_file = tmp_path / "exdev_dst.jpg"
    real_os_link = os.link

    def _exdev_on_first(src: Path | str, dst: Path | str) -> None:
        if Path(src) == src_file and Path(dst) == dst_file:
            raise OSError(errno.EXDEV, "Cross-device link")
        real_os_link(src, dst)

    monkeypatch.setattr("os.link", _exdev_on_first)
    AtomicFS.link_no_overwrite(src_file, dst_file)
    assert dst_file.lstat().st_mtime_ns == exact_ns

    # 6. Stage 4 DEC-045 must never overwrite date_source="manual_mtime"
    still_path = write_synthetic_jpeg(cfg.needs_date_dir / "IMG_1.jpg")
    raw_path = write_synthetic_dng(cfg.needs_date_dir / "IMG_1.dng")
    still = PipelineCandidate(
        item_id="still-1",
        scope="needs_date",
        source_path=still_path,
        current_path=still_path,
        original_inbox_folder="trip",
        file_size=still_path.stat().st_size,
        mtime_ns=0,
        media_type="photo",
        format_ext=".jpg",
        original_sha256="1" * 64,
        date_precision="exact",
        date_source="manual_mtime",
        resolved_timestamp="2024-06-15T13:20:30+02:00",
    )
    raw_pair = PipelineCandidate(
        item_id="raw-1",
        scope="inbox",
        source_path=raw_path,
        current_path=raw_path,
        original_inbox_folder="trip",
        file_size=raw_path.stat().st_size,
        mtime_ns=0,
        media_type="photo",
        format_ext=".dng",
        original_sha256="2" * 64,
        date_precision="exact",
        date_source="internal_exif",
        resolved_timestamp="2025-01-01T10:00:00+02:00",
    )
    with ExifToolBatchAdapter() as et:
        run_stage4_companions(
            [still, raw_pair],
            [],
            [],
            cfg,
            et,
            StagingDestinationAllocator(cfg),
            [],
            [],
            set(),
            mode="NEEDS_DATE_REENTRY",
            batch_tz="+02:00",
        )
    assert still.date_source == "manual_mtime"
    assert still.resolved_timestamp == "2024-06-15T13:20:30+02:00"


def test_cr002_setup_config_show_precedence_and_cross_library_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_a = tmp_path / "My Photos"
    inc_a = tmp_path / "Incoming A"
    inc_alt = tmp_path / "Incoming Alt"
    data_a = tmp_path / "data_a"
    lib_b = tmp_path / "Second Library"
    inc_b = tmp_path / "Incoming B"
    lib_a.mkdir()
    inc_a.mkdir()
    inc_alt.mkdir()
    data_a.mkdir()
    lib_b.mkdir()
    inc_b.mkdir()

    # Unconfigured fails fast on normal command, config show returns exit 0 configured=false
    assert runner.invoke(app, ["index", "--json"]).exit_code == 2
    res_unconf = runner.invoke(app, ["config", "show", "--json"])
    assert res_unconf.exit_code == 0, res_unconf.output
    assert json.loads(res_unconf.stdout)["configured"] is False

    # Same-tier conflict rejected (CLI pair and Env pair)
    res_cli_conf = runner.invoke(
        app,
        ["--library", str(lib_a), "--archive-root", str(lib_b), "config", "show", "--json"],
    )
    assert res_cli_conf.exit_code == 2

    monkeypatch.setenv("PLA_LIBRARY", str(lib_a))
    monkeypatch.setenv("PLA_ARCHIVE_ROOT", str(lib_b))
    res_env_conf = runner.invoke(app, ["config", "show", "--json"])
    assert res_env_conf.exit_code == 2

    # Explicit CLI flag overrides conflicting env pair cleanly
    res_cli_override = runner.invoke(
        app,
        ["--library", str(lib_a), "--incoming", str(inc_a), "config", "show", "--json"],
    )
    assert res_cli_override.exit_code == 0, res_cli_override.output
    cfg_over = json.loads(res_cli_override.stdout)
    assert cfg_over["sources"]["library_root"] == "cli"
    assert cfg_over["sources"]["data_dir"] == "auto"
    monkeypatch.delenv("PLA_LIBRARY")
    monkeypatch.delenv("PLA_ARCHIVE_ROOT")

    # setup --json missing required args fails fast with PolicyError
    assert runner.invoke(app, ["setup", "--json"]).exit_code == 2

    # setup against non-existent library without --yes requires confirmation
    missing_lib = tmp_path / "Does Not Exist"
    assert (
        runner.invoke(
            app, ["setup", "--library", str(missing_lib), "--incoming", str(inc_a), "--json"]
        ).exit_code
        == 2
    )
    res_decline_missing = runner.invoke(
        app,
        ["setup", "--library", str(missing_lib), "--incoming", str(inc_a)],
        input="n\n",
    )
    assert res_decline_missing.exit_code == 0
    assert not missing_lib.exists()  # DEC-004: setup must not create library dir either
    profile_file = Path(os.environ["XDG_CONFIG_HOME"]) / "photo-library-agent" / "profile.json"
    assert not profile_file.exists()

    # Create profile with explicit data_a and tz=+03:00
    res_setup = runner.invoke(
        app,
        [
            "setup",
            "--library",
            str(lib_a),
            "--incoming",
            str(inc_a),
            "--data-dir",
            str(data_a),
            "--tz",
            "+03:00",
            "--yes",
            "--json",
        ],
    )
    assert res_setup.exit_code == 0, res_setup.output
    assert (profile_file.stat().st_mode & 0o777) == 0o600
    assert (profile_file.parent.stat().st_mode & 0o777) == 0o700

    # Overwriting existing profile without --yes fails in --json mode & aborts on n\n
    assert (
        runner.invoke(
            app, ["setup", "--library", str(lib_a), "--incoming", str(inc_a), "--json"]
        ).exit_code
        == 2
    )
    res_decline_overwrite = runner.invoke(
        app, ["setup", "--library", str(lib_a), "--incoming", str(inc_a)], input="n\n"
    )
    assert res_decline_overwrite.exit_code == 0

    # Same-library incoming override keeps data_a and +03:00
    res_same_lib = runner.invoke(app, ["--incoming", str(inc_alt), "config", "show", "--json"])
    assert res_same_lib.exit_code == 0, res_same_lib.output
    same_data = json.loads(res_same_lib.stdout)
    assert same_data["data_dir"] == str(data_a.resolve())
    assert same_data["batch_tz"] == "+03:00"
    assert same_data["sources"]["incoming_root"] == "cli"

    # Cross-library override (--library lib_b) requires --incoming & isolates data_a/tz
    res_cross_missing_inc = runner.invoke(app, ["--library", str(lib_b), "reconcile", "--json"])
    assert res_cross_missing_inc.exit_code == 2

    res_cross_ok = runner.invoke(
        app,
        ["--library", str(lib_b), "--incoming", str(inc_b), "config", "show", "--json"],
    )
    assert res_cross_ok.exit_code == 0, res_cross_ok.output
    cross_data = json.loads(res_cross_ok.stdout)
    assert cross_data["configured"] is True
    assert cross_data["data_dir"] != str(data_a.resolve())
    assert cross_data["data_dir_auto_derived"] is True
    assert cross_data["batch_tz"] is None

    # setup --clear-tz clears saved batch_tz
    res_clear = runner.invoke(
        app,
        [
            "setup",
            "--library",
            str(lib_a),
            "--incoming",
            str(inc_a),
            "--clear-tz",
            "--yes",
            "--json",
        ],
    )
    assert res_clear.exit_code == 0, res_clear.output
    assert json.loads(res_clear.stdout)["batch_tz"] is None


def test_cr002_auto_datadir_darwin_and_legacy_sandbox_stderr_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib = tmp_path / "Сімейний Архів"
    inc = tmp_path / "incoming"
    lib.mkdir()
    inc.mkdir()

    # Create legacy ./sandbox/data/library.db in an isolated temp CWD
    cwd = tmp_path / "repo_cwd"
    legacy_db = cwd / "sandbox" / "data" / "library.db"
    with LibraryDB(legacy_db):
        pass
    monkeypatch.chdir(cwd)

    res = runner.invoke(
        app, ["--library", str(lib), "--incoming", str(inc), "config", "show", "--json"]
    )
    assert res.exit_code == 0, res.output
    parsed_stdout = json.loads(res.stdout)  # stdout must remain valid JSON despite stderr warning
    assert parsed_stdout["data_dir_auto_derived"] is True
    assert "Legacy database detected" in res.stderr

    # Verify darwin default path when XDG_DATA_HOME is unset
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr("photo_library_agent.config.sys.platform", "darwin")
    res_mac = runner.invoke(
        app, ["--library", str(lib), "--incoming", str(inc), "config", "show", "--json"]
    )
    assert res_mac.exit_code == 0, res_mac.output
    mac_data_dir = json.loads(res_mac.stdout)["data_dir"]
    assert "/Library/Application Support/photo-library-agent/libraries/" in mac_data_dir


def test_index_backfill_phash_populates_archive_and_needs_date_without_sha_recompute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_workspace_config(tmp_path)
    jpg_arch = write_synthetic_jpeg(
        cfg.archive_root / "2026/01 Січень/2026-01-05/2026-01-05 (10-00-00).jpg",
        size=(64, 64),
        color=(100, 140, 200),
    )
    dng_prev = write_synthetic_dng(
        cfg.archive_root / "2026/01 Січень/2026-01-05/2026-01-05 (10-01-00).dng",
        preview_size=(64, 48),
    )
    dng_noprev = write_synthetic_dng(
        cfg.archive_root / "2026/01 Січень/2026-01-05/2026-01-05 (10-02-00).dng",
    )
    nd_photo = write_synthetic_jpeg(
        cfg.needs_date_dir / "undated.jpg", size=(64, 64), color=(20, 80, 180)
    )

    # First index without --backfill-phash simulates M1.1 index with perceptual_hash = NULL.
    with PhotoLibraryCore(cfg) as core:
        stats1 = core.index_archive(backfill_phash=False)
        assert stats1.total_files == 3
    nd_id = _seed_needs_date_file(cfg, "nd-backfill-1", nd_photo)

    with LibraryDB(cfg.db_path) as db:
        for rec in db.list_archive_items():
            assert rec.perceptual_hash is None
        nd_row = db.get_staging_journal(nd_id)
        assert nd_row is not None and nd_row.perceptual_hash is None

    # Spy on SHA and pixel_hash computation to verify zero recomputation during backfill.
    orig_sha = AtomicFS.sha256_file
    sha_calls = 0

    def _spy_sha(path: Path) -> str:
        nonlocal sha_calls
        sha_calls += 1
        return orig_sha(path)

    pixel_calls = 0
    orig_pixel = media_decoder.compute_pixel_hash_and_dims

    def _spy_pixel(path: Path, *, include_phash: bool = False) -> media_decoder.DecodedImageInfo:
        nonlocal pixel_calls
        pixel_calls += 1
        return orig_pixel(path, include_phash=include_phash)

    monkeypatch.setattr(AtomicFS, "sha256_file", staticmethod(_spy_sha))
    monkeypatch.setattr(media_decoder, "compute_pixel_hash_and_dims", _spy_pixel)

    res = runner.invoke(
        app,
        [
            "--library",
            str(cfg.archive_root),
            "--incoming",
            str(cfg.staging_root),
            "--data-dir",
            str(cfg.data_dir),
            "index",
            "--backfill-phash",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    idx_out = json.loads(res.stdout)
    assert idx_out["skipped_unchanged"] == 3
    assert idx_out["corrupt_logged"] == 0
    assert sha_calls == 0
    assert pixel_calls == 0

    with LibraryDB(cfg.db_path) as db:
        items = {r.path: r for r in db.list_archive_items()}
        r_jpg = items["2026/01 Січень/2026-01-05/2026-01-05 (10-00-00).jpg"]
        r_dng_prev = items["2026/01 Січень/2026-01-05/2026-01-05 (10-01-00).dng"]
        r_dng_noprev = items["2026/01 Січень/2026-01-05/2026-01-05 (10-02-00).dng"]

        assert r_jpg.perceptual_hash is not None
        assert int64_to_uint64(r_jpg.perceptual_hash) >= 0
        assert r_dng_prev.perceptual_hash is not None
        # Valid RAW without embedded preview preserves perceptual_hash=None cleanly (DEC-049)
        assert r_dng_noprev.perceptual_hash is None
        assert r_dng_noprev.is_unreadable is False

        nd_updated = db.get_staging_journal(nd_id)
        assert nd_updated is not None and nd_updated.perceptual_hash is not None
        assert jpg_arch.exists() and dng_prev.exists() and dng_noprev.exists()


def test_cr001_use_mtime_video_3gp_exemptions_and_localized_epoch(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")
    target_epoch = datetime(2024, 7, 1, 10, 0, 0, tzinfo=UTC).timestamp()  # +02:00 => 12:00:00

    mov = write_synthetic_video_iso(cfg.needs_date_dir / "clip.mov", creation_utc=None)
    gp3 = write_synthetic_video_iso(
        cfg.needs_date_dir / "legacy.3gp",
        major_brand=b"3gp4",
        compat_brands=b"3gp4isom",
        creation_utc=None,
    )
    _seed_needs_date_file(cfg, "vid-mov", mov, mtime_epoch=target_epoch)
    _seed_needs_date_file(cfg, "vid-3gp", gp3, mtime_epoch=target_epoch + 10)

    res = runner.invoke(
        app,
        [
            "--library",
            str(cfg.archive_root),
            "--incoming",
            str(cfg.staging_root),
            "--data-dir",
            str(cfg.data_dir),
            "needs-date",
            "resolve",
            "--batch-id",
            "batch-cr001",
            "--use-mtime",
            "--tz",
            "+02:00",
            "--yes",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert out["execution_result"]["archived_count"] == 2

    arch_mov = cfg.archive_root / "2024/07 Липень/2024-07-01/2024-07-01 (12-00-00).mov"
    arch_3gp = cfg.archive_root / "2024/07 Липень/2024-07-01/2024-07-01 (12-00-10).3gp"
    assert arch_mov.exists() and arch_3gp.exists()

    with ExifToolBatchAdapter() as et:
        vtags, verrs = et.read_tags_batch([arch_mov, arch_3gp])
        assert not verrs
        assert vtags[arch_mov]["Track1:MediaCreateDate"] == "2024:07:01 10:00:00"
        assert str(vtags[arch_mov].get("Keys:CreationDate", "")).startswith(
            "2024:07:01 12:00:00+02:00"
        )
        assert vtags[arch_3gp]["Track1:MediaCreateDate"] == "2024:07:01 10:00:10"
        assert str(vtags[arch_3gp].get("Keys:CreationDate", "")).startswith(
            "2024:07:01 12:00:10+02:00"
        )

    # Exempt 1980-01-01 (w/ --confirm-pre-1995) and 2000-01-01 under --use-mtime
    p_1980 = write_synthetic_jpeg(cfg.needs_date_dir / "y1980.jpg")
    id_1980 = _seed_needs_date_file(
        cfg, "nd-1980", p_1980, mtime_epoch=datetime(1980, 1, 1, 0, 2, 0, tzinfo=UTC).timestamp()
    )
    p_2000 = write_synthetic_jpeg(cfg.needs_date_dir / "y2000.jpg")
    id_2000 = _seed_needs_date_file(
        cfg, "nd-2000", p_2000, mtime_epoch=datetime(2000, 1, 1, 0, 2, 0, tzinfo=UTC).timestamp()
    )
    with PhotoLibraryCore(cfg) as core:
        plan_1980 = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[id_1980]),
            NeedsDateResolution(action="use_mtime", confirm_pre_1995=True),
            batch_tz="UTC",
        )
        assert plan_1980.archive_actions[0].date_source == "manual_mtime"
        plan_2000 = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[id_2000]),
            NeedsDateResolution(action="use_mtime"),
            batch_tz="UTC",
        )
        assert plan_2000.archive_actions[0].date_source == "manual_mtime"

    # Negative TZ localization landing on 1970-01-01 must fail even if UTC was 1970-01-02
    p_edge70 = write_synthetic_jpeg(cfg.needs_date_dir / "edge1970.jpg")
    id_edge70 = _seed_needs_date_file(
        cfg,
        "nd-edge70",
        p_edge70,
        mtime_epoch=datetime(1970, 1, 2, 1, 0, 0, tzinfo=UTC).timestamp(),
    )
    with PhotoLibraryCore(cfg) as core, pytest.raises(PolicyError, match="1970"):
        core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[id_edge70]),
            NeedsDateResolution(action="use_mtime"),
            batch_tz="-03:00",
        )

    # Symlink / missing current_path rejected
    sym_target = tmp_path / "outside.jpg"
    write_synthetic_jpeg(sym_target)
    sym_nd = cfg.needs_date_dir / "sym.jpg"
    sym_nd.symlink_to(sym_target)
    with LibraryDB(cfg.db_path) as db:
        now = utc_now_iso()
        id_sym = _test_uuid("nd-sym")
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id=id_sym,
                item_type="MEDIA",
                source_path=str(cfg.inbox_dir / "sym.jpg"),
                current_path=str(sym_nd),
                original_sha256="9" * 64,
                execution_state="NEEDS_DATE",
                created_at=now,
                updated_at=now,
            )
        )
    with PhotoLibraryCore(cfg) as core, pytest.raises(PolicyError):
        core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[id_sym]),
            NeedsDateResolution(action="use_mtime"),
        )


def test_cr002_env_precedence_interactive_setup_and_symlink_or_file_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib1 = tmp_path / "lib1"
    inc1 = tmp_path / "inc1"
    inc_env = tmp_path / "inc_env"
    data_env = tmp_path / "data_env"
    lib2 = tmp_path / "lib2"
    inc2 = tmp_path / "inc2"
    for p in (lib1, inc1, inc_env, data_env, lib2, inc2):
        p.mkdir()

    custom_prof = tmp_path / "custom" / "prof.json"
    monkeypatch.setenv("PLA_PROFILE", str(custom_prof))

    # Interactive setup prompts for missing paths and 'y' confirmations on missing lib + overwrite
    missing_interactive_lib = tmp_path / "new_lib_interactive"
    res_inter = runner.invoke(
        app,
        ["setup"],
        input=f"{missing_interactive_lib}\n{inc1}\ny\n",
    )
    assert res_inter.exit_code == 0, res_inter.output
    assert custom_prof.exists()
    missing_interactive_lib.mkdir()

    # Overwrite with 'y' interactively + explicit --data-dir
    res_over = runner.invoke(
        app,
        ["setup", "--library", str(lib1), "--incoming", str(inc1), "--data-dir", str(data_env)],
        input="y\n",
    )
    assert res_over.exit_code == 0, res_over.output

    # Envvars override saved profile, and CLI overrides envvars
    monkeypatch.setenv("PLA_INCOMING", str(inc_env))
    res_env_wins = runner.invoke(app, ["config", "show", "--json"])
    assert res_env_wins.exit_code == 0
    d_env = json.loads(res_env_wins.stdout)
    assert d_env["incoming_root"] == str(inc_env.resolve())
    assert d_env["sources"]["incoming_root"] == "env"

    monkeypatch.setenv("PLA_STAGING_ROOT", str(inc2))
    assert runner.invoke(app, ["config", "show", "--json"]).exit_code == 2  # env conflict
    res_cli_wins = runner.invoke(app, ["--incoming", str(inc1), "config", "show", "--json"])
    assert res_cli_wins.exit_code == 0
    assert json.loads(res_cli_wins.stdout)["sources"]["incoming_root"] == "cli"
    monkeypatch.delenv("PLA_STAGING_ROOT")

    # PLA_LIBRARY cross-library isolation requires PLA_INCOMING & drops profile data_env
    monkeypatch.setenv("PLA_LIBRARY", str(lib2))
    monkeypatch.delenv("PLA_INCOMING")
    assert runner.invoke(app, ["reconcile", "--json"]).exit_code == 2
    monkeypatch.setenv("PLA_INCOMING", str(inc2))
    res_env_cross = runner.invoke(app, ["config", "show", "--json"])
    assert res_env_cross.exit_code == 0
    d_cross = json.loads(res_env_cross.stdout)
    assert d_cross["data_dir"] != str(data_env.resolve())
    assert d_cross["data_dir_auto_derived"] is True
    monkeypatch.delenv("PLA_LIBRARY")
    monkeypatch.delenv("PLA_INCOMING")

    # Regular file root, symlink root, symlink profile, malformed JSON rejected cleanly
    reg_file = tmp_path / "regular_file.txt"
    reg_file.write_text("not a dir", encoding="utf-8")
    assert (
        runner.invoke(
            app, ["setup", "--library", str(reg_file), "--incoming", str(inc1), "--yes"]
        ).exit_code
        == 2
    )
    assert (
        runner.invoke(
            app, ["--library", str(reg_file), "--incoming", str(inc1), "config", "show"]
        ).exit_code
        == 2
    )
    assert (
        runner.invoke(
            app, ["--library", str(reg_file), "--incoming", str(inc1), "reconcile"]
        ).exit_code
        == 2
    )

    sym_lib = tmp_path / "sym_lib"
    sym_lib.symlink_to(lib1)
    assert (
        runner.invoke(
            app,
            [
                "setup",
                "--library",
                str(lib1),
                "--archive-root",
                str(sym_lib),
                "--incoming",
                str(inc1),
                "--yes",
            ],
        ).exit_code
        == 2
    )

    # Overlapping roots rejected in setup
    assert (
        runner.invoke(
            app, ["setup", "--library", str(lib1), "--incoming", str(lib1 / "sub"), "--yes"]
        ).exit_code
        == 2
    )

    # Malformed / symlink profile fails cleanly
    custom_prof.write_text("{not json", encoding="utf-8")
    assert runner.invoke(app, ["reconcile", "--json"]).exit_code == 2
    sym_prof = tmp_path / "sym_profile.json"
    sym_prof.symlink_to(reg_file)
    assert runner.invoke(app, ["--profile", str(sym_prof), "reconcile", "--json"]).exit_code == 2


def test_backfill_phash_algo_reset_rollback_nfd_corrupt_and_reentry_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = make_workspace_config(tmp_path)
    # Use decomposed NFD filename so on ext4/APFS walked abs_p must be used instead of NFC string
    nfd_name = unicodedata.normalize("NFD", "2026/02 Лютий/2026-02-01/Їжак_01.jpg")
    nfd_photo = write_synthetic_jpeg(
        cfg.archive_root / nfd_name, size=(64, 64), color=(50, 90, 140)
    )

    dng_corrupt_prev = write_synthetic_dng(
        cfg.archive_root / "2026/02 Лютий/2026-02-01/badprev.dng",
        preview_size=(64, 48),
    )
    nd_healthy = write_synthetic_jpeg(
        cfg.needs_date_dir / "healthy_nd.jpg", size=(64, 64), color=(90, 120, 40)
    )
    nd_corrupt = cfg.needs_date_dir / "corrupt_nd.jpg"
    nd_corrupt.write_bytes(b"\xff\xd8\xff\xe0" + b"corrupt-nd" * 4)

    with PhotoLibraryCore(cfg) as core:
        s0 = core.index_archive(backfill_phash=False)
        assert s0.total_files == 2 and s0.new_indexed == 2 and s0.corrupt_logged == 0

    # Corrupt embedded JPEG scan bytes after indexing while keeping size & mtime_ns unchanged
    # so Phase A skips unchanged files and Phase B (_backfill_missing_phashes) hits preview error.
    dng_st = dng_corrupt_prev.lstat()
    dng_bytes = bytearray(dng_corrupt_prev.read_bytes())
    soi_idx = dng_bytes.index(b"\xff\xd8\xff")
    for idx in range(soi_idx + 20, len(dng_bytes)):
        dng_bytes[idx] = 0xAA
    dng_corrupt_prev.write_bytes(bytes(dng_bytes))
    os.utime(dng_corrupt_prev, ns=(dng_st.st_atime_ns, dng_st.st_mtime_ns))

    nd_healthy_id = _seed_needs_date_file(
        cfg,
        "nd-reentry-phash",
        nd_healthy,
        mtime_epoch=datetime(2024, 8, 1, 10, 0, 0, tzinfo=UTC).timestamp(),
    )
    nd_corrupt_id = _seed_needs_date_file(cfg, "nd-corrupt-phash", nd_corrupt)

    # Simulate stale algo version 'phash_v0' and test rollback on mid-backfill VolumeIOError
    with LibraryDB(cfg.db_path) as db, db.transaction():
        db.conn.execute(
            "UPDATE index_metadata SET perceptual_hash_algo_version = 'phash_v0' WHERE id = 1"
        )
        db.conn.execute("UPDATE archive_items SET perceptual_hash = 999")

    orig_update_batch = LibraryDB.update_archive_perceptual_hashes_batch

    def _boom_update(self: LibraryDB, updates: object) -> int:
        raise VolumeIOError("simulated disk fail mid backfill")

    monkeypatch.setattr(LibraryDB, "update_archive_perceptual_hashes_batch", _boom_update)
    with PhotoLibraryCore(cfg) as core, pytest.raises(VolumeIOError):
        core.index_archive(backfill_phash=True)
    monkeypatch.setattr(LibraryDB, "update_archive_perceptual_hashes_batch", orig_update_batch)

    # Rollback must preserve original 'phash_v0' and 999 atomically (CODE-001)
    with LibraryDB(cfg.db_path) as db:
        assert db.get_index_metadata().perceptual_hash_algo_version == "phash_v0"
        vals = {r.perceptual_hash for r in db.list_archive_items()}
        assert vals == {999}

    # Now run real backfill: NFD photo succeeds, corrupt DNG logged, corrupt ND stays untouched
    with PhotoLibraryCore(cfg) as core:
        s1 = core.index_archive(backfill_phash=True)
        assert s1.corrupt_logged == 1
        assert nfd_photo.exists() and dng_corrupt_prev.exists()

    with LibraryDB(cfg.db_path) as db:
        meta = db.get_index_metadata()
        assert meta.perceptual_hash_algo_version == "phash_dct64_v1"
        items = {r.path: r for r in db.list_archive_items()}
        nfc_key = unicodedata.normalize("NFC", nfd_name)
        assert items[nfc_key].perceptual_hash is not None
        assert items[nfc_key].perceptual_hash != 999
        assert items["2026/02 Лютий/2026-02-01/badprev.dng"].is_unreadable is True
        assert items["2026/02 Лютий/2026-02-01/badprev.dng"].perceptual_hash is None

        row_nd_h = db.get_staging_journal(nd_healthy_id)
        row_nd_c = db.get_staging_journal(nd_corrupt_id)
        assert row_nd_h is not None and row_nd_h.perceptual_hash is not None
        expected_phash = row_nd_h.perceptual_hash
        assert row_nd_c is not None and row_nd_c.perceptual_hash is None
        assert nd_corrupt.exists()  # index_archive never deletes/moves _needs_date files

    # SPEC-001: resolving nd_healthy preserves perceptual_hash all the way to archive_items
    with PhotoLibraryCore(cfg) as core:
        plan = core.plan_needs_date_resolution(
            NeedsDateFilter(item_ids=[nd_healthy_id]),
            NeedsDateResolution(action="use_mtime"),
            batch_tz="+02:00",
        )
        assert plan.archive_actions[0].perceptual_hash == expected_phash
        res_exec = core.execute_plan(plan.plan_token)
        assert res_exec.status == "SUCCEEDED"

    with LibraryDB(cfg.db_path) as db:
        archived_rows = {r.path: r for r in db.list_archive_items()}
        assert (
            archived_rows["2024/08 Серпень/2024-08-01/2024-08-01 (12-00-00).jpg"].perceptual_hash
            == expected_phash
        )
