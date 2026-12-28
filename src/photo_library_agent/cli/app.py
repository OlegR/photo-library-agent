"""Typer + Rich CLI surface for Photo Library Organizer Agent."""

from __future__ import annotations

import errno
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from pydantic import BaseModel, ValidationError
from rich.console import Console
from rich.markup import escape as markup_escape
from rich.table import Table

from photo_library_agent.agent import AgentExecutor
from photo_library_agent.config import (
    ConfigShowReport,
    SetupResult,
    WorkspaceNotConfiguredError,
    WorkspaceProfile,
    WorkspaceResolution,
    assert_root_not_symlink_or_file,
    default_profile_path,
    derive_auto_data_dir,
    load_workspace_profile,
    parse_timezone_spec,
    resolve_cli_workspace,
    save_workspace_profile,
)
from photo_library_agent.contracts import (
    DryRunPlan,
    NeedsDateActionType,
    NeedsDateBatch,
    NeedsDateFilter,
    NeedsDateResolution,
    PendingPreferenceChange,
    PreferenceSnapshot,
    ProgressEvent,
    sanitize_terminal_text,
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
from photo_library_agent.guardrails import CLAMP_BOUNDS, DEFAULT_PREFERENCES, GuardrailsPolicy

app = typer.Typer(
    name="photo-agent",
    help="Local-first deterministic photo and video organizer CLI.",
    no_args_is_help=True,
)
needs_date_app = typer.Typer(
    name="needs-date",
    help="Inspect and resolve items waiting in _needs_date/.",
    no_args_is_help=True,
)
config_app = typer.Typer(
    name="config",
    help="Inspect resolved workspace configuration.",
    no_args_is_help=True,
)
prefs_app = typer.Typer(
    name="prefs",
    help="Inspect, update, or reset M1.2 threshold preferences.",
    no_args_is_help=True,
)
app.add_typer(needs_date_app, name="needs-date")
app.add_typer(config_app, name="config")
app.add_typer(prefs_app, name="prefs")

_stdout_console = Console()
_stderr_console = Console(stderr=True)


@dataclass
class _CliOptions:
    library: Path | None
    archive_root: Path | None
    incoming: Path | None
    staging_root: Path | None
    data_dir: Path | None
    profile: Path | None
    warned_legacy_db: bool = False


def _get_cli_options(ctx: typer.Context) -> _CliOptions:
    opts = ctx.obj
    if isinstance(opts, _CliOptions):
        return opts
    return _CliOptions(
        library=None,
        archive_root=None,
        incoming=None,
        staging_root=None,
        data_dir=None,
        profile=None,
    )


def _resolve_workspace(ctx: typer.Context, tz: str | None = None) -> WorkspaceResolution:
    opts = _get_cli_options(ctx)
    return resolve_cli_workspace(
        cli_library=opts.library,
        cli_archive_root=opts.archive_root,
        cli_incoming=opts.incoming,
        cli_staging_root=opts.staging_root,
        cli_data_dir=opts.data_dir,
        cli_tz=tz,
        cli_profile=opts.profile,
    )


def _build_core(ctx: typer.Context, tz: str | None = None) -> PhotoLibraryCore:
    opts = _get_cli_options(ctx)
    resolution = _resolve_workspace(ctx, tz=tz)
    if resolution.legacy_sandbox_db_warning and not opts.warned_legacy_db:
        _stderr_console.print(f"[yellow]WARNING:[/yellow] {resolution.legacy_sandbox_db_warning}")
        opts.warned_legacy_db = True
    return PhotoLibraryCore(resolution.config)


def _merge_opt(a: Path | None, b: Path | None, label: str) -> Path | None:
    if a is not None and b is not None:
        if a.expanduser().resolve(strict=False) != b.expanduser().resolve(strict=False):
            raise PolicyError(f"Conflicting values specified for {label}: {a} vs {b}")
        if a.expanduser().is_symlink():
            return a
        if b.expanduser().is_symlink():
            return b
        return a
    return b if b is not None else a


def _emit_json(model: BaseModel) -> None:
    typer.echo(model.model_dump_json(indent=2))


def _safe_rich(value: object, *, multiline: bool = False, max_len: int = 512) -> str:
    return markup_escape(sanitize_terminal_text(value, multiline=multiline, max_len=max_len))


def _print_plan_summary(plan: DryRunPlan) -> None:
    table = Table(
        title=f"DryRunPlan ({_safe_rich(plan.mode)}) - token: {_safe_rich(plan.plan_token)}"
    )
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
            f"  [dim]{_safe_rich(action.planned_action)}[/dim] "
            f"{_safe_rich(action.current_path)} -> {_safe_rich(action.target_path)}"
        )
    if len(plan.all_actions) > 20:
        _stdout_console.print(f"  ... ({len(plan.all_actions) - 20} more actions)")
    for warning in plan.warnings:
        _stdout_console.print(
            f"[yellow]WARNING [{_safe_rich(warning.code)}]:[/yellow] {_safe_rich(warning.message)}"
        )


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
            reasons = _safe_rich(", ".join(item.anomaly_reasons) or "-")
            meta_parts: list[str] = [f"[yellow]{reasons}[/yellow]"]
            if item.camera:
                meta_parts.append(f"camera={_safe_rich(item.camera)}")
            if item.current_timestamp:
                meta_parts.append(f"date={_safe_rich(item.current_timestamp)}")
            hints_str = _format_candidate_hints(item.candidate_hints)
            if hints_str != "-":
                meta_parts.append(_safe_rich(hints_str))
            _stdout_console.print(
                f"  [dim]{idx}.[/dim] [bold]{_safe_rich(display_file)}[/bold]  |  "
                + "  |  ".join(meta_parts),
                soft_wrap=True,
            )
            _stdout_console.print(
                f"     [cyan]id:[/cyan] {_safe_rich(item.item_id)}", soft_wrap=True
            )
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
    elif isinstance(exc, OSError):
        vol_errnos = {
            errno.ENOSPC,
            errno.EIO,
            errno.EROFS,
            errno.EACCES,
            errno.EPERM,
            errno.EDQUOT,
            errno.ENXIO,
        }
        exit_code = 5 if exc.errno in vol_errnos else 2
    elif isinstance(exc, (ValueError, ValidationError)):
        exit_code = 2

    if json_mode:
        typer.echo(
            json.dumps({"error": type(exc).__name__, "message": str(exc), "exit_code": exit_code}),
            err=True,
        )
    else:
        _stderr_console.print(
            f"[red]{_safe_rich(type(exc).__name__)}:[/red] {_safe_rich(exc, max_len=400)}"
        )
    return exit_code


_CLI_HANDLED_ERRORS = (
    PolicyError,
    VolumeIOError,
    ExternalToolError,
    ValueError,
    ValidationError,
    FileNotFoundError,
    OSError,
)


@app.callback()
def main_callback(
    ctx: typer.Context,
    library: Annotated[
        Path | None,
        typer.Option("--library", help="Path to main photo library (<ARCHIVE_ROOT>)."),
    ] = None,
    archive_root: Annotated[
        Path | None,
        typer.Option("--archive-root", help="Alias for --library (<ARCHIVE_ROOT>)."),
    ] = None,
    incoming: Annotated[
        Path | None,
        typer.Option("--incoming", help="Path to incoming/review workspace (<STAGING_ROOT>)."),
    ] = None,
    staging_root: Annotated[
        Path | None,
        typer.Option("--staging-root", help="Alias for --incoming (<STAGING_ROOT>)."),
    ] = None,
    data_dir: Annotated[
        Path | None,
        typer.Option("--data-dir", help="Override SQLite library.db state directory."),
    ] = None,
    profile: Annotated[
        Path | None,
        typer.Option("--profile", help="Path to saved workspace profile.json."),
    ] = None,
) -> None:
    """Capture workspace CLI overrides lazily (no disk/profile mutation in callback)."""
    ctx.obj = _CliOptions(
        library=library,
        archive_root=archive_root,
        incoming=incoming,
        staging_root=staging_root,
        data_dir=data_dir,
        profile=profile,
    )


@app.command("setup")
def setup_cmd(
    ctx: typer.Context,
    library: Annotated[
        Path | None,
        typer.Option("--library", help="Path to main photo library (<ARCHIVE_ROOT>)."),
    ] = None,
    archive_root: Annotated[
        Path | None,
        typer.Option("--archive-root", help="Alias for --library (<ARCHIVE_ROOT>)."),
    ] = None,
    incoming: Annotated[
        Path | None,
        typer.Option("--incoming", help="Path to incoming/review workspace (<STAGING_ROOT>)."),
    ] = None,
    staging_root: Annotated[
        Path | None,
        typer.Option("--staging-root", help="Alias for --incoming (<STAGING_ROOT>)."),
    ] = None,
    data_dir: Annotated[
        Path | None,
        typer.Option("--data-dir", help="Optional explicit SQLite library.db directory."),
    ] = None,
    profile: Annotated[
        Path | None,
        typer.Option("--profile", help="Override profile.json destination path."),
    ] = None,
    tz: Annotated[
        str | None,
        typer.Option("--tz", help="Default batch timezone (+02:00 or IANA)."),
    ] = None,
    clear_tz: Annotated[
        bool,
        typer.Option("--clear-tz", help="Explicitly clear saved default timezone."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", help="Confirm overwrites or missing library path without prompts."),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Configure and save the local workspace profile (CR-002 / DEC-055)."""
    try:
        opts = _get_cli_options(ctx)
        eff_profile = _merge_opt(opts.profile, profile, "--profile")
        profile_path = default_profile_path(eff_profile)

        root_lib = _merge_opt(opts.library, library, "--library")
        root_arc = _merge_opt(opts.archive_root, archive_root, "--archive-root")
        root_inc = _merge_opt(opts.incoming, incoming, "--incoming")
        root_stg = _merge_opt(opts.staging_root, staging_root, "--staging-root")
        root_dat = _merge_opt(opts.data_dir, data_dir, "--data-dir")

        chosen_lib = _merge_opt(root_lib, root_arc, "--library / --archive-root")
        chosen_inc = _merge_opt(root_inc, root_stg, "--incoming / --staging-root")

        if tz is not None and clear_tz:
            raise PolicyError("Cannot specify both --tz and --clear-tz.")
        if tz is not None:
            parse_timezone_spec(tz)
        eff_tz = None if clear_tz else tz

        if chosen_lib is None:
            if json_output:
                raise PolicyError("--library is required when running setup with --json.")
            try:
                raw_lib = typer.prompt("Photo library path (--library)")
            except typer.Abort as exc:
                raise PolicyError("--library is required.") from exc
            if not raw_lib.strip():
                raise PolicyError("--library must not be empty.")
            chosen_lib = Path(raw_lib.strip())

        if chosen_inc is None:
            if json_output:
                raise PolicyError("--incoming is required when running setup with --json.")
            try:
                raw_inc = typer.prompt("Incoming workspace path (--incoming)")
            except typer.Abort as exc:
                raise PolicyError("--incoming is required.") from exc
            if not raw_inc.strip():
                raise PolicyError("--incoming must not be empty.")
            chosen_inc = Path(raw_inc.strip())

        lib_checked = assert_root_not_symlink_or_file(chosen_lib, "library_root")
        inc_checked = assert_root_not_symlink_or_file(chosen_inc, "incoming_root")
        dat_checked = (
            assert_root_not_symlink_or_file(root_dat, "data_dir") if root_dat is not None else None
        )
        effective_data_dir = (
            dat_checked.resolve(strict=False)
            if dat_checked is not None
            else derive_auto_data_dir(lib_checked)
        )
        GuardrailsPolicy.validate_roots_non_overlap(lib_checked, inc_checked, effective_data_dir)

        existing = load_workspace_profile(profile_path)
        warnings: list[str] = []

        if existing is not None:
            warn_msg = f"Existing workspace profile found at {profile_path}."
            if not yes:
                if json_output:
                    raise PolicyError(f"{warn_msg} Pass --yes to overwrite in --json mode.")
                _stderr_console.print(f"[yellow]WARNING:[/yellow] {warn_msg}")
                if not typer.confirm(f"Overwrite {profile_path}?", default=False):
                    _stdout_console.print("Aborted before saving workspace profile.")
                    return
            warnings.append(f"Overwrote existing profile: {profile_path}")

        if not lib_checked.exists():
            warn_msg = f"Library directory does not exist yet: {lib_checked}"
            if not yes:
                if json_output:
                    raise PolicyError(f"{warn_msg}. Pass --yes to save anyway in --json mode.")
                _stderr_console.print(f"[yellow]WARNING:[/yellow] {warn_msg}")
                if not typer.confirm("Save workspace profile anyway?", default=False):
                    _stdout_console.print("Aborted before saving workspace profile.")
                    return
            warnings.append(warn_msg)

        new_profile = WorkspaceProfile(
            library_root=lib_checked.resolve(strict=False),
            incoming_root=inc_checked.resolve(strict=False),
            data_dir=dat_checked.resolve(strict=False) if dat_checked is not None else None,
            batch_tz=eff_tz,
        )
        save_workspace_profile(profile_path, new_profile)
        result = SetupResult(
            profile_path=str(profile_path),
            library_root=str(new_profile.library_root),
            incoming_root=str(new_profile.incoming_root),
            data_dir=str(effective_data_dir),
            data_dir_auto_derived=(new_profile.data_dir is None),
            batch_tz=new_profile.batch_tz,
            warnings=warnings,
        )
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc

    if json_output:
        _emit_json(result)
    else:
        _stdout_console.print(
            f"Saved workspace profile: {result.profile_path}\n"
            f"  library:  {result.library_root}\n"
            f"  incoming: {result.incoming_root}\n"
            f"  data_dir: {result.data_dir}"
            + (" (auto)" if result.data_dir_auto_derived else "")
            + (f"\n  batch_tz: {result.batch_tz}" if result.batch_tz else "")
        )


@config_app.command("show")
def config_show_cmd(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Display resolved workspace configuration read-only without mutating files."""
    opts = _get_cli_options(ctx)
    profile_path = default_profile_path(opts.profile)
    try:
        profile = load_workspace_profile(profile_path)
        profile_exists = profile is not None
        try:
            resolution = _resolve_workspace(ctx)
        except WorkspaceNotConfiguredError as exc:
            report = ConfigShowReport(
                configured=False,
                profile_path=str(profile_path),
                profile_exists=profile_exists,
                error=str(exc),
            )
        else:
            GuardrailsPolicy.validate_roots_non_overlap(
                resolution.config.archive_root,
                resolution.config.staging_root,
                resolution.config.data_dir,
            )
            report = ConfigShowReport(
                configured=True,
                profile_path=str(resolution.profile_path),
                profile_exists=resolution.profile_loaded,
                library_root=str(resolution.config.resolved_archive_root),
                incoming_root=str(resolution.config.resolved_staging_root),
                data_dir=str(resolution.config.resolved_data_dir),
                data_dir_auto_derived=(resolution.data_dir_source == "auto"),
                batch_tz=resolution.config.batch_tz,
                sources={
                    "library_root": resolution.library_source,
                    "incoming_root": resolution.incoming_source,
                    "data_dir": resolution.data_dir_source,
                    "batch_tz": resolution.batch_tz_source,
                },
                legacy_sandbox_db_warning=resolution.legacy_sandbox_db_warning,
            )
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc

    if report.legacy_sandbox_db_warning:
        _stderr_console.print(f"[yellow]WARNING:[/yellow] {report.legacy_sandbox_db_warning}")

    if json_output:
        _emit_json(report)
        return

    if not report.configured:
        detail = f"\nDetail: {report.error}" if report.error else ""
        _stdout_console.print(
            f"Workspace is not configured (profile: {report.profile_path}).{detail}\n"
            "Run 'photo-agent setup' or pass --library and --incoming."
        )
        return

    _stdout_console.print(
        f"Configured workspace (profile: {report.profile_path}):\n"
        f"  library:  {report.library_root} [{report.sources.get('library_root')}]\n"
        f"  incoming: {report.incoming_root} [{report.sources.get('incoming_root')}]\n"
        f"  data_dir: {report.data_dir} [{report.sources.get('data_dir')}]\n"
        f"  batch_tz: {report.batch_tz or '(host local)'} [{report.sources.get('batch_tz')}]"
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
    backfill_phash: Annotated[
        bool,
        typer.Option(
            "--backfill-phash",
            help="Populate missing phash_dct64_v1 values without recomputing SHA/pixel hashes.",
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Index ARCHIVE_ROOT read-only into LibraryDB."""
    try:
        with _build_core(ctx) as core:
            stats = core.index_archive(backfill_phash=backfill_phash)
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
            plan = core.plan_inbox_ingest(batch_tz=core.config.batch_tz)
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
    use_mtime: Annotated[bool, typer.Option("--use-mtime")] = False,
    clock_shift: Annotated[str | None, typer.Option("--clock-shift")] = None,
    tz_retag: Annotated[str | None, typer.Option("--tz-retag")] = None,
    confirm_existing: Annotated[bool, typer.Option("--confirm-existing")] = False,
    confirm_pre_1995: Annotated[bool, typer.Option("--confirm-pre-1995")] = False,
    tz: Annotated[str | None, typer.Option("--tz")] = None,
    yes: Annotated[bool, typer.Option("--yes")] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Resolve _needs_date/ items with mandatory DryRunPlan preview (DEC-014, DEC-039, DEC-054)."""
    provided: list[tuple[NeedsDateActionType, str | None]] = []
    if assign_date is not None:
        provided.append(("assign_date", assign_date))
    if assign_approx is not None:
        provided.append(("assign_approx", assign_approx))
    if use_mtime:
        provided.append(("use_mtime", None))
    if clock_shift is not None:
        provided.append(("clock_shift", clock_shift))
    if tz_retag is not None:
        provided.append(("tz_retag", tz_retag))
    if confirm_existing:
        provided.append(("confirm_existing", None))

    if len(provided) != 1:
        err = PolicyError(
            "Specify exactly one of --assign-date, --assign-approx, --use-mtime, "
            "--clock-shift, --tz-retag, or --confirm-existing."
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
            plan = core.plan_needs_date_resolution(
                criteria, resolution, batch_tz=core.config.batch_tz
            )
            _confirm_and_execute_plan(core, plan, yes=yes, json_output=json_output)
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc


def _print_preference_snapshot(snap: PreferenceSnapshot) -> None:
    table = Table(title="M1.2 Preferences (Clamped by Guardrails)")
    table.add_column("Key", style="cyan")
    table.add_column("Value", justify="right", style="bold")
    table.add_column("Default", justify="right")
    table.add_column("Allowed Range", justify="center")
    table.add_column("Updated By", style="dim")

    rec_map = {rec.key: rec for rec in snap.records}
    for key, (lo, hi) in CLAMP_BOUNDS.items():
        rec = rec_map.get(key)
        table.add_row(
            key,
            f"{float(getattr(snap, key)):.4g}",
            f"{float(DEFAULT_PREFERENCES[key]):.4g}",
            f"[{lo}, {hi}]",
            rec.updated_by if rec else "default",
        )
    _stdout_console.print(table)


@prefs_app.command("show")
def prefs_show_cmd(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Display resolved M1.2 threshold preferences."""
    try:
        with _build_core(ctx) as core:
            snap = core.get_preferences()
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc

    if json_output:
        _emit_json(snap)
    else:
        _print_preference_snapshot(snap)


@prefs_app.command("set")
def prefs_set_cmd(
    ctx: typer.Context,
    key: Annotated[str, typer.Argument(help="Preference threshold key.")],
    value: Annotated[float, typer.Argument(help="Numeric threshold within Guardrails bounds.")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Set one M1.2 preference threshold (fails fast with PolicyError if out of bounds)."""
    try:
        GuardrailsPolicy.validate_preference_write(key, value)
        with _build_core(ctx) as core:
            proposal = core.propose_preference_change(key=key, value=value, reset=False)
            snap = core.commit_preference_change(proposal.proposal_token, actor="cli")
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc

    if json_output:
        _emit_json(snap)
    else:
        _stdout_console.print(f"Updated {proposal.key} -> {proposal.proposed_value}.")
        _print_preference_snapshot(snap)


@prefs_app.command("reset")
def prefs_reset_cmd(
    ctx: typer.Context,
    key: Annotated[str | None, typer.Argument(help="Preference key to reset.")] = None,
    all_keys: Annotated[
        bool, typer.Option("--all", help="Reset all preferences back to defaults.")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Reset one preference key or --all keys back to defaults."""
    try:
        if all_keys and key is not None:
            raise PolicyError("Cannot specify both <key> and --all.")
        if not all_keys and key is None:
            raise PolicyError("Specify <key> or --all.")
        if not all_keys and key is not None:
            GuardrailsPolicy.validate_preference_key(key)
        target_key = "all" if all_keys else (key or "")
        with _build_core(ctx) as core:
            proposal = core.propose_preference_change(key=target_key, value=None, reset=True)
            snap = core.commit_preference_change(proposal.proposal_token, actor="cli")
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_output)) from exc

    if json_output:
        _emit_json(snap)
    else:
        label = "all preferences" if all_keys else target_key
        _stdout_console.print(f"Reset {label} to defaults.")
        _print_preference_snapshot(snap)


def _confirm_agent_plan(plan: DryRunPlan) -> bool:
    _print_plan_summary(plan)
    try:
        return bool(typer.confirm("Execute this DryRunPlan?", default=False))
    except (typer.Abort, EOFError):
        return False


def _confirm_agent_preference(proposal: PendingPreferenceChange) -> bool:
    table = Table(title=f"Pending Preference {'Reset' if proposal.reset else 'Update'}")
    table.add_column("Key", style="cyan")
    table.add_column("Current", justify="right")
    table.add_column("Proposed", justify="right", style="bold")
    for ch in proposal.changes:
        table.add_row(ch.key, f"{ch.previous_value:.4g}", f"{ch.proposed_value:.4g}")
    _stdout_console.print(table)
    try:
        return bool(typer.confirm("Commit this preference change?", default=False))
    except (typer.Abort, EOFError):
        return False


def _emit_agent_progress(event: ProgressEvent) -> None:
    _stderr_console.print(f"[dim][{_safe_rich(event.stage)}][/dim] {_safe_rich(event.message)}")


@app.command("chat")
def chat_cmd(
    ctx: typer.Context,
    tz: Annotated[str | None, typer.Option("--tz", help="Batch timezone (+02:00 or IANA).")] = None,
    model: Annotated[
        str | None, typer.Option("--model", help="Override local Ollama VLM/LLM model name.")
    ] = None,
) -> None:
    """Interactive M1.2 natural-language ReAct assistant session (ADR-005 loopback Ollama)."""
    try:
        opts = _get_cli_options(ctx)
        resolution = _resolve_workspace(ctx, tz=tz)
        if resolution.legacy_sandbox_db_warning and not opts.warned_legacy_db:
            _stderr_console.print(
                f"[yellow]WARNING:[/yellow] {resolution.legacy_sandbox_db_warning}"
            )
            opts.warned_legacy_db = True

        cfg = resolution.config
        if model is not None:
            cleaned_model = model.strip()
            if not cleaned_model:
                raise PolicyError("--model must not be empty.")
            cfg = cfg.model_copy(update={"vlm_model": cleaned_model, "vlm_enabled": True})
        if not cfg.vlm_enabled:
            raise PolicyError("Chat mode requires local Ollama enabled (PLA_VLM_ENABLED=1).")

        with PhotoLibraryCore(cfg) as core:
            executor = AgentExecutor(
                core,
                confirm_plan=_confirm_agent_plan,
                confirm_preference=_confirm_agent_preference,
                on_progress=_emit_agent_progress,
            )
            _stdout_console.print(
                f"[bold]Photo Library Agent Chat[/bold] (model={cfg.vlm_model}, "
                f"url={cfg.vlm_base_url}). Type 'exit' or 'quit' to leave."
            )
            try:
                while True:
                    try:
                        user_line = typer.prompt("you")
                    except (typer.Abort, EOFError):
                        break
                    trimmed = user_line.strip()
                    if not trimmed:
                        continue
                    if trimmed.lower() in {"exit", "quit", ":q"}:
                        break
                    try:
                        turn = executor.run_turn(trimmed)
                    except _CLI_HANDLED_ERRORS as exc:
                        _handle_error(exc, json_mode=False)
                        continue
                    if turn.reply:
                        safe_reply = _safe_rich(turn.reply, multiline=True, max_len=4096)
                        _stdout_console.print(f"[green]agent:[/green] {safe_reply}")
                    elif turn.reached_max_steps:
                        _stdout_console.print(
                            "[yellow]Reached maximum tool steps for this turn "
                            "without a summary.[/yellow]"
                        )
            finally:
                executor.unload_model()
    except _CLI_HANDLED_ERRORS as exc:
        raise typer.Exit(code=_handle_error(exc, json_mode=False)) from exc
