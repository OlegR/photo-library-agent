"""Typer + Rich CLI surface for Photo Library Organizer Agent (M1.1 only)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from pydantic import BaseModel, ValidationError
from rich.console import Console
from rich.table import Table

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    DryRunPlan,
    NeedsDateActionType,
    NeedsDateBatch,
    NeedsDateFilter,
    NeedsDateResolution,
)
from photo_library_agent.core import PhotoLibraryCore
from photo_library_agent.errors import (
    ConflictAbortError,
    ExternalToolError,
    LockBusyError,
    PlanStaleError,
    PolicyError,
    VolumeIOError,
)

app = typer.Typer(
    name="photo-agent",
    help="Local-first deterministic photo and video ingestion CLI (M1.1).",
    no_args_is_help=True,
)
needs_date_app = typer.Typer(
    name="needs-date",
    help="Inspect and resolve items waiting in _needs_date/.",
    no_args_is_help=True,
)
app.add_typer(needs_date_app, name="needs-date")

_stdout_console = Console()
_stderr_console = Console(stderr=True)


@dataclass
class _CliState:
    archive_root: Path
    staging_root: Path
    data_dir: Path


def _build_core(ctx: typer.Context, tz: str | None = None) -> PhotoLibraryCore:
    state = ctx.obj
    assert isinstance(state, _CliState)
    cfg = RuntimeConfig(
        archive_root=state.archive_root,
        staging_root=state.staging_root,
        data_dir=state.data_dir,
        batch_tz=tz,
    )
    return PhotoLibraryCore(cfg)


def _emit_json(model: BaseModel) -> None:
    typer.echo(model.model_dump_json(indent=2))


def _print_plan_summary(plan: DryRunPlan) -> None:
    table = Table(title=f"DryRunPlan ({plan.mode}) - token: {plan.plan_token}")
    table.add_column("Category", style="cyan")
    table.add_column("Count", justify="right", style="bold")
    table.add_row("Source Scope Files", str(len(plan.source_scope)))
    table.add_row("Archive Actions", str(len(plan.archive_actions)))
    table.add_row("Review Quarantine Actions", str(len(plan.review_actions)))
    table.add_row("Needs-Date Actions", str(len(plan.needs_date_actions)))
    table.add_row("OS Junk Cleanup Actions", str(len(plan.cleanup_actions)))
    table.add_row("Warnings", str(len(plan.warnings)))
    _stdout_console.print(table)
    for action in plan.all_actions[:20]:
        _stdout_console.print(
            f"  [dim]{action.planned_action}[/dim] {action.current_path} -> {action.target_path}"
        )
    if len(plan.all_actions) > 20:
        _stdout_console.print(f"  ... ({len(plan.all_actions) - 20} more actions)")
    for warning in plan.warnings:
        _stdout_console.print(f"[yellow]WARNING [{warning.code}]:[/yellow] {warning.message}")


def _format_candidate_hints(hints: dict[str, object]) -> str:
    parts: list[str] = []
    if "file_mtime" in hints:
        parts.append(f"mtime={hints['file_mtime']}")
    if "filename_timestamp_hint" in hints:
        parts.append(f"fn={hints['filename_timestamp_hint']}")
    if "original_exif_date" in hints:
        parts.append(f"exif={hints['original_exif_date']}")
    for key, val in hints.items():
        if key not in {
            "file_mtime",
            "filename_timestamp_hint",
            "original_exif_date",
            "original_inbox_folder",
        }:
            parts.append(f"{key}={val}")
    return "; ".join(parts) or "-"


def _print_needs_date_batch(batch: NeedsDateBatch) -> None:
    if batch.items:
        _stdout_console.print(f"[bold]_needs_date/ items ({len(batch.items)}):[/bold]")
        for idx, item in enumerate(batch.items, start=1):
            file_name = Path(item.current_path).name
            display_file = (
                f"{item.original_inbox_folder}/{file_name}"
                if item.original_inbox_folder and item.original_inbox_folder != "."
                else file_name
            )
            reasons = ", ".join(item.anomaly_reasons) or "-"
            meta_parts: list[str] = [f"[yellow]{reasons}[/yellow]"]
            if item.camera:
                meta_parts.append(f"camera={item.camera}")
            if item.current_timestamp:
                meta_parts.append(f"date={item.current_timestamp}")
            hints_str = _format_candidate_hints(item.candidate_hints)
            if hints_str != "-":
                meta_parts.append(hints_str)
            _stdout_console.print(
                f"  [dim]{idx}.[/dim] [bold]{display_file}[/bold]  |  " + "  |  ".join(meta_parts),
                soft_wrap=True,
            )
            _stdout_console.print(f"     [cyan]id:[/cyan] {item.item_id}", soft_wrap=True)
    _stdout_console.print(f"Found {len(batch.items)} items in _needs_date/.")


def _handle_error(exc: Exception, json_mode: bool) -> int:
    exit_code = 2
    if isinstance(
        exc,
        (
            VolumeIOError,
            ExternalToolError,
            PlanStaleError,
            ConflictAbortError,
            LockBusyError,
            PolicyError,
        ),
    ):
        exit_code = exc.exit_code
    elif isinstance(exc, (ValueError, ValidationError, FileNotFoundError)):
        exit_code = 2

    if json_mode:
        typer.echo(
            json.dumps({"error": type(exc).__name__, "message": str(exc), "exit_code": exit_code}),
            err=True,
        )
    else:
        _stderr_console.print(f"[red]{type(exc).__name__}:[/red] {exc}")
    return exit_code


_CLI_HANDLED_ERRORS = (
    PolicyError,
    VolumeIOError,
    ExternalToolError,
    ValueError,
    ValidationError,
    FileNotFoundError,
)


@app.callback()
def main_callback(
    ctx: typer.Context,
    archive_root: Annotated[
        Path,
        typer.Option("--archive-root", envvar="PLA_ARCHIVE_ROOT", help="Path to ARCHIVE_ROOT."),
    ] = Path("sandbox/archive"),
    staging_root: Annotated[
        Path,
        typer.Option("--staging-root", envvar="PLA_STAGING_ROOT", help="Path to STAGING_ROOT."),
    ] = Path("sandbox/staging"),
    data_dir: Annotated[
        Path,
        typer.Option("--data-dir", envvar="PLA_DATA_DIR", help="Path to SQLite library.db dir."),
    ] = Path("sandbox/data"),
) -> None:
    """Configure workspace roots for Photo Library Organizer Agent."""
    ctx.obj = _CliState(
        archive_root=archive_root,
        staging_root=staging_root,
        data_dir=data_dir,
    )


@app.command("reconcile")
def reconcile_cmd(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Run Crash-Reconcile First (Steps 0-3) under .agent.lock."""
    try:
        with _build_core(ctx) as core:
            report = core.reconcile()
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc

    if json_output:
        _emit_json(report)
    else:
        _stdout_console.print(
            f"Reconcile completed: planned_pruned={report.pruned_planned_count}, "
            f"staged={report.reconciled_staged_count}, "
            f"pre_hash={report.reconciled_pre_hash_count}, "
            f"rolled_back={report.rolled_back_count}, "
            f"tmp_cleaned={report.cleaned_tmp_count}, "
            f"partial_cleaned={report.cleaned_partial_count}."
        )


@app.command("index")
def index_cmd(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Index ARCHIVE_ROOT read-only into LibraryDB."""
    try:
        with _build_core(ctx) as core:
            stats = core.index_archive()
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc

    if json_output:
        _emit_json(stats)
    else:
        _stdout_console.print(
            f"Indexed {stats.total_files} media files (new={stats.new_indexed}, "
            f"unchanged={stats.skipped_unchanged}, pruned={stats.pruned_deleted}, "
            f"index_version={stats.index_version}, {stats.duration_sec:.2f}s)."
        )


def _confirm_and_execute_plan(
    core: PhotoLibraryCore,
    plan: DryRunPlan,
    *,
    yes: bool,
    json_output: bool,
) -> None:
    if json_output:
        if not yes:
            _emit_json(plan)
            return
        result = core.execute_plan(plan.plan_token)
        typer.echo(
            json.dumps(
                {
                    "dry_run_plan": json.loads(plan.model_dump_json()),
                    "execution_result": json.loads(result.model_dump_json()),
                },
                indent=2,
            )
        )
        return

    _print_plan_summary(plan)
    if not yes and not typer.confirm("Execute this DryRunPlan?", default=False):
        _stdout_console.print("Aborted by user before mutation (DryRunPlan preserved).")
        return
    result = core.execute_plan(plan.plan_token)
    _stdout_console.print(
        f"Execution {result.status}: archived={result.archived_count}, "
        f"quarantined={result.quarantined_count}, needs_date={result.needs_date_count}, "
        f"junk_unlinked={result.unlinked_junk_count}."
    )


@app.command("ingest")
def ingest_cmd(
    ctx: typer.Context,
    tz: Annotated[str | None, typer.Option("--tz", help="Batch timezone (+02:00 or IANA).")] = None,
    yes: Annotated[
        bool, typer.Option("--yes", help="Execute immediately after DryRunPlan.")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Generate DryRunPlan for _inbox/ and optionally confirm execution (DEC-014)."""
    try:
        with _build_core(ctx, tz=tz) as core:
            plan = core.plan_inbox_ingest(batch_tz=tz)
            _confirm_and_execute_plan(core, plan, yes=yes, json_output=json_output)
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc


@app.command("apply")
def apply_cmd(
    ctx: typer.Context,
    plan_token: Annotated[str, typer.Argument(help="Token from a prior DryRunPlan preview.")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Execute a previously previewed DryRunPlan by plan_token."""
    try:
        with _build_core(ctx) as core:
            result = core.execute_plan(plan_token)
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc

    if json_output:
        _emit_json(result)
    else:
        _stdout_console.print(
            f"Execution {result.status} (token={result.plan_token}): "
            f"archived={result.archived_count}, quarantined={result.quarantined_count}, "
            f"needs_date={result.needs_date_count}, junk_unlinked={result.unlinked_junk_count}."
        )


def _parse_filter(
    batch_id: str | None,
    folder: str | None,
    camera: str | None,
    reason: str | None,
    ids: str | None,
) -> NeedsDateFilter:
    item_ids = [s.strip() for s in ids.split(",") if s.strip()] if ids else None
    return NeedsDateFilter(
        batch_id=batch_id,
        folder=folder,
        camera=camera,
        reason=reason,
        item_ids=item_ids,
    )


@needs_date_app.command("list")
def needs_date_list_cmd(
    ctx: typer.Context,
    batch_id: Annotated[str | None, typer.Option("--batch-id")] = None,
    folder: Annotated[str | None, typer.Option("--folder")] = None,
    camera: Annotated[str | None, typer.Option("--camera")] = None,
    reason: Annotated[str | None, typer.Option("--reason")] = None,
    ids: Annotated[str | None, typer.Option("--ids", help="Comma-separated item IDs.")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """List items waiting in _needs_date/."""
    criteria = _parse_filter(batch_id, folder, camera, reason, ids)
    try:
        with _build_core(ctx) as core:
            batch = core.list_needs_date(criteria)
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc

    if json_output:
        _emit_json(batch)
    else:
        _print_needs_date_batch(batch)


@needs_date_app.command("resolve")
def needs_date_resolve_cmd(
    ctx: typer.Context,
    batch_id: Annotated[str | None, typer.Option("--batch-id")] = None,
    ids: Annotated[str | None, typer.Option("--ids", help="Comma-separated item IDs.")] = None,
    folder: Annotated[str | None, typer.Option("--folder")] = None,
    camera: Annotated[str | None, typer.Option("--camera")] = None,
    reason: Annotated[str | None, typer.Option("--reason")] = None,
    assign_date: Annotated[str | None, typer.Option("--assign-date")] = None,
    assign_approx: Annotated[str | None, typer.Option("--assign-approx")] = None,
    clock_shift: Annotated[str | None, typer.Option("--clock-shift")] = None,
    tz_retag: Annotated[str | None, typer.Option("--tz-retag")] = None,
    confirm_existing: Annotated[bool, typer.Option("--confirm-existing")] = False,
    confirm_pre_1995: Annotated[bool, typer.Option("--confirm-pre-1995")] = False,
    tz: Annotated[str | None, typer.Option("--tz")] = None,
    yes: Annotated[bool, typer.Option("--yes")] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Resolve _needs_date/ items with mandatory DryRunPlan preview (DEC-014, DEC-039)."""
    provided: list[tuple[NeedsDateActionType, str | None]] = []
    if assign_date is not None:
        provided.append(("assign_date", assign_date))
    if assign_approx is not None:
        provided.append(("assign_approx", assign_approx))
    if clock_shift is not None:
        provided.append(("clock_shift", clock_shift))
    if tz_retag is not None:
        provided.append(("tz_retag", tz_retag))
    if confirm_existing:
        provided.append(("confirm_existing", None))

    if len(provided) != 1:
        err = PolicyError(
            "Specify exactly one of --assign-date, --assign-approx, --clock-shift, "
            "--tz-retag, or --confirm-existing."
        )
        raise typer.Exit(code=_handle_error(err, json_output))

    action_name, action_value = provided[0]
    criteria = _parse_filter(batch_id, folder, camera, reason, ids)
    resolution = NeedsDateResolution(
        action=action_name,
        value=action_value,
        confirm_pre_1995=confirm_pre_1995,
    )

    try:
        with _build_core(ctx, tz=tz) as core:
            plan = core.plan_needs_date_resolution(criteria, resolution, batch_tz=tz)
            _confirm_and_execute_plan(core, plan, yes=yes, json_output=json_output)
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc
