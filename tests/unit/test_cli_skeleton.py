"""CLI walking skeleton tests using Typer CliRunner."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from photo_library_agent.cli import app
from photo_library_agent.config import RuntimeConfig
from photo_library_agent.guardrails import GuardrailsPolicy
from tests.fixtures.synthetic import write_synthetic_jpeg, write_synthetic_png

runner = CliRunner()


def _base_args(tmp_path: Path) -> list[str]:
    return [
        "--archive-root",
        str(tmp_path / "archive"),
        "--staging-root",
        str(tmp_path / "staging"),
        "--data-dir",
        str(tmp_path / "data"),
    ]


def test_cli_reconcile_index_ingest_and_apply_exit_codes(tmp_path: Path) -> None:
    (tmp_path / "archive").mkdir()
    (tmp_path / "staging" / "_inbox").mkdir(parents=True)
    (tmp_path / "data").mkdir()

    write_synthetic_jpeg(tmp_path / "archive" / "sample.jpg")
    # Disguised PNG as .jpg -> Stage 1 routes to _review/unsupported/
    write_synthetic_png(tmp_path / "staging" / "_inbox" / "banner.jpg")
    (tmp_path / "staging" / "_inbox" / ".DS_Store").write_bytes(b"junk")

    base = _base_args(tmp_path)

    res_rec = runner.invoke(app, [*base, "reconcile", "--json"])
    assert res_rec.exit_code == 0, res_rec.output
    assert json.loads(res_rec.output)["pruned_planned_count"] == 0

    res_idx = runner.invoke(app, [*base, "index", "--json"])
    assert res_idx.exit_code == 0, res_idx.output
    assert json.loads(res_idx.output)["total_files"] == 1

    # Dry-run ingest without --yes prints DryRunPlan JSON and leaves files untouched
    res_plan = runner.invoke(app, [*base, "ingest", "--json"])
    assert res_plan.exit_code == 0, res_plan.output
    plan_data = json.loads(res_plan.output)
    assert len(plan_data["review_actions"]) == 1
    assert (tmp_path / "staging" / "_inbox" / "banner.jpg").exists()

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
