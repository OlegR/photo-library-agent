"""CLI walking skeleton & PhotoLibraryCore incremental indexing tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from photo_library_agent.cli import app
from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import StagingJournalRecord
from photo_library_agent.core import PhotoLibraryCore
from photo_library_agent.db import LibraryDB
from photo_library_agent.db.store import utc_now_iso
from photo_library_agent.errors import VolumeIOError
from photo_library_agent.guardrails import GuardrailsPolicy
from photo_library_agent.tools.fs_tx import AtomicFS
from tests.fixtures.synthetic import write_synthetic_jpeg, write_synthetic_png

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolated_profile_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_cfg"))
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


def _base_args(tmp_path: Path) -> list[str]:
    return [
        "--archive-root",
        str(tmp_path / "archive"),
        "--staging-root",
        str(tmp_path / "staging"),
        "--data-dir",
        str(tmp_path / "data"),
    ]


def test_cli_unconfigured_fails_fast_instead_of_sandbox_default() -> None:
    res = runner.invoke(app, ["reconcile", "--json"])
    assert res.exit_code == 2
    res_cfg = runner.invoke(app, ["config", "show", "--json"])
    assert res_cfg.exit_code == 0, res_cfg.output
    assert json.loads(res_cfg.output)["configured"] is False


def test_cli_library_incoming_aliases_match_archive_staging(tmp_path: Path) -> None:
    (tmp_path / "archive").mkdir()
    (tmp_path / "staging" / "_inbox").mkdir(parents=True)
    res = runner.invoke(
        app,
        [
            "--library",
            str(tmp_path / "archive"),
            "--incoming",
            str(tmp_path / "staging"),
            "config",
            "show",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["configured"] is True
    assert data["data_dir_auto_derived"] is True
    assert data["sources"]["library_root"] == "cli"
    assert data["sources"]["incoming_root"] == "cli"
    assert data["sources"]["data_dir"] == "auto"


def test_cli_reconcile_index_ingest_and_apply_exit_codes(tmp_path: Path) -> None:
    (tmp_path / "archive").mkdir()
    (tmp_path / "staging" / "_inbox").mkdir(parents=True)
    (tmp_path / "data").mkdir()

    arc_photo = write_synthetic_jpeg(tmp_path / "archive" / "sample.jpg")
    write_synthetic_png(tmp_path / "staging" / "_inbox" / "banner.jpg")
    (tmp_path / "staging" / "_inbox" / ".DS_Store").write_bytes(b"junk")

    base = _base_args(tmp_path)

    res_rec = runner.invoke(app, [*base, "reconcile", "--json"])
    assert res_rec.exit_code == 0, res_rec.output
    assert json.loads(res_rec.output)["pruned_planned_count"] == 0

    res_idx1 = runner.invoke(app, [*base, "index", "--json"])
    assert res_idx1.exit_code == 0, res_idx1.output
    idx1 = json.loads(res_idx1.output)
    assert idx1["total_files"] == 1 and idx1["new_indexed"] == 1

    # Second unchanged index skips unchanged file and does NOT advance index_version
    res_idx2 = runner.invoke(app, [*base, "index", "--json"])
    assert res_idx2.exit_code == 0
    idx2 = json.loads(res_idx2.output)
    assert idx2["skipped_unchanged"] == 1
    assert idx2["index_version"] == idx1["index_version"]

    # Deleting archive file prunes stale row on third scan
    arc_photo.unlink()
    res_idx3 = runner.invoke(app, [*base, "index", "--json"])
    assert res_idx3.exit_code == 0
    idx3 = json.loads(res_idx3.output)
    assert idx3["pruned_deleted"] == 1
    assert idx3["index_version"] > idx2["index_version"]

    # Interactive ingest declined -> exit 0, plan preserved, files untouched
    res_decline = runner.invoke(app, [*base, "ingest"], input="n\n")
    assert res_decline.exit_code == 0
    assert "DryRunPlan" in res_decline.output
    assert (tmp_path / "staging" / "_inbox" / "banner.jpg").exists()

    # Dry-run ingest --json without --yes prints DryRunPlan JSON
    res_plan = runner.invoke(app, [*base, "ingest", "--json"])
    assert res_plan.exit_code == 0, res_plan.output
    plan_data = json.loads(res_plan.output)
    assert len(plan_data["review_actions"]) == 1

    # Two-step apply executes the DryRunPlan
    res_apply = runner.invoke(app, [*base, "apply", plan_data["plan_token"], "--json"])
    assert res_apply.exit_code == 0, res_apply.output
    exec_data = json.loads(res_apply.output)
    assert exec_data["status"] == "SUCCEEDED"
    assert exec_data["quarantined_count"] == 1
    assert exec_data["unlinked_junk_count"] == 1
    assert not (tmp_path / "staging" / "_inbox" / "banner.jpg").exists()
    assert (tmp_path / "staging" / "_review" / "unsupported" / "banner.jpg").exists()

    # Re-applying consumed token returns exit code 4 (PlanStaleError)
    res_stale = runner.invoke(app, [*base, "apply", plan_data["plan_token"], "--json"])
    assert res_stale.exit_code == 4


def test_cli_needs_date_list_resolve_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PLA_VLM_ENABLED", "0")
    cfg = RuntimeConfig(
        archive_root=tmp_path / "archive",
        staging_root=tmp_path / "staging",
        data_dir=tmp_path / "data",
        vlm_enabled=False,
    )
    cfg.archive_root.mkdir()
    cfg.needs_date_dir.mkdir(parents=True)
    nd_photo = write_synthetic_jpeg(cfg.needs_date_dir / "undated.jpg")

    with LibraryDB(cfg.db_path) as db:
        now = utc_now_iso()
        db.upsert_staging_journal(
            StagingJournalRecord(
                item_id="item-nd-1",
                item_type="MEDIA",
                needs_date_batch_id="batch-1",
                source_path=str(cfg.inbox_dir / "trip" / "undated.jpg"),
                current_path=str(nd_photo),
                original_inbox_folder="trip",
                anomaly_reasons_json='["missing_date"]',
                original_sha256=AtomicFS.sha256_file(nd_photo),
                execution_state="NEEDS_DATE",
                created_at=now,
                updated_at=now,
            )
        )

    base = _base_args(tmp_path)
    res_table = runner.invoke(app, [*base, "needs-date", "list", "--batch-id", "batch-1"])
    assert res_table.exit_code == 0, res_table.output
    assert "item-nd-1" in res_table.output
    assert "trip/undated.jpg" in res_table.output
    assert "missing_date" in res_table.output
    assert "mtime=" in res_table.output
    assert "Found 1 items in _needs_date/." in res_table.output

    res_list = runner.invoke(app, [*base, "needs-date", "list", "--batch-id", "batch-1", "--json"])
    assert res_list.exit_code == 0, res_list.output
    listed = json.loads(res_list.output)
    assert len(listed["items"]) == 1
    assert listed["items"][0]["item_id"] == "item-nd-1"
    assert "file_mtime" in listed["items"][0]["candidate_hints"]

    # Rejects ambiguous 0 or 2 resolution flags with exit code 2
    res_no_flag = runner.invoke(app, [*base, "needs-date", "resolve", "--batch-id", "batch-1"])
    assert res_no_flag.exit_code == 2
    res_two_flags = runner.invoke(
        app,
        [
            *base,
            "needs-date",
            "resolve",
            "--batch-id",
            "batch-1",
            "--assign-date",
            "2026-12-01T10:00:00",
            "--confirm-existing",
        ],
    )
    assert res_two_flags.exit_code == 2

    res_resolve = runner.invoke(
        app,
        [
            *base,
            "needs-date",
            "resolve",
            "--ids",
            "item-nd-1",
            "--assign-date",
            "2026-12-01T10:00:00",
            "--json",
        ],
    )
    assert res_resolve.exit_code == 0, res_resolve.output
    assert json.loads(res_resolve.output)["mode"] == "NEEDS_DATE_REENTRY"

    # VolumeIOError maps strictly to exit code 5
    def fail_volume_io(*args: object, **kwargs: object) -> object:
        raise VolumeIOError("simulated ENOSPC")

    monkeypatch.setattr(PhotoLibraryCore, "reconcile", fail_volume_io)
    res_io = runner.invoke(app, [*base, "reconcile", "--json"])
    assert res_io.exit_code == 5


def test_cli_overlapping_roots_returns_exit_code_2(tmp_path: Path) -> None:
    arc = tmp_path / "archive"
    arc.mkdir()
    res = runner.invoke(
        app,
        [
            "--archive-root",
            str(arc),
            "--staging-root",
            str(arc),
            "--data-dir",
            str(tmp_path / "data"),
            "reconcile",
            "--json",
        ],
    )
    assert res.exit_code == 2


def test_cli_lock_busy_returns_exit_code_3(tmp_path: Path) -> None:
    cfg = RuntimeConfig(
        archive_root=tmp_path / "archive",
        staging_root=tmp_path / "staging",
        data_dir=tmp_path / "data",
    )
    guard = GuardrailsPolicy(cfg)
    with guard.acquire_flock():
        res = runner.invoke(app, [*_base_args(tmp_path), "reconcile", "--json"])
    assert res.exit_code == 3
