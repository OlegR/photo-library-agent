"""Headless PhotoLibraryCore Facade (TECH_SPEC §3.1, ADR-003, SIMP-002)."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from photo_library_agent.config import RuntimeConfig, parse_timezone_spec
from photo_library_agent.contracts import (
    ArchiveItemRecord,
    DryRunPlan,
    ExecutionResult,
    IndexStats,
    MediaType,
    NeedsDateBatch,
    NeedsDateFilter,
    NeedsDateResolution,
    ProgressEvent,
    ReconcileReport,
)
from photo_library_agent.db.store import LibraryDB, utc_now_iso
from photo_library_agent.errors import PolicyError, VolumeIOError
from photo_library_agent.guardrails.policy import GuardrailsPolicy
from photo_library_agent.pipeline.crash_reconcile import CrashReconcileService
from photo_library_agent.pipeline.planner import (
    filter_needs_date_items,
    plan_inbox,
    plan_reentry,
)
from photo_library_agent.pipeline.stage8_execute import StagingTxManager
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.fs_tx import ReadOnlyArchiveFS
from photo_library_agent.tools.magic_bytes import ALLOWED_MEDIA_EXTS, VIDEO_EXTS


class PhotoLibraryCore:
    """Single typed facade enforcing GuardrailsPolicy and Crash-Reconcile First."""

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        db: LibraryDB | None = None,
        exiftool: ExifToolBatchAdapter | None = None,
    ) -> None:
        self.config = config
        self.guardrails = GuardrailsPolicy(config)
        self._owns_db = db is None
        self._owns_exiftool = exiftool is None
        self.db = db or LibraryDB(config.db_path)
        self.exiftool = exiftool or ExifToolBatchAdapter()
        self.archive_fs = ReadOnlyArchiveFS(config.resolved_archive_root)
        self.reconciler = CrashReconcileService(config, self.db)
        self.tx_manager = StagingTxManager(config, self.db, self.exiftool)

    def __enter__(self) -> PhotoLibraryCore:
        self.db.connect()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_exiftool:
            self.exiftool.close()
        if self._owns_db:
            self.db.close()

    def reconcile(
        self,
        on_progress: Callable[[ProgressEvent], None] | None = None,
    ) -> ReconcileReport:
        """Acquire .agent.lock and execute Crash-Reconcile Steps 0-3."""
        with self.guardrails.acquire_flock():
            if on_progress is not None:
                on_progress(
                    ProgressEvent(
                        stage="reconcile",
                        processed_count=0,
                        total_count=1,
                        current_item=None,
                        message="Running Crash-Reconcile Steps 0-3.",
                    )
                )
            report = self.reconciler.reconcile_all()
            if on_progress is not None:
                on_progress(
                    ProgressEvent(
                        stage="reconcile",
                        processed_count=1,
                        total_count=1,
                        current_item=None,
                        message="Crash-Reconcile completed.",
                    )
                )
            return report

    def index_archive(
        self,
        on_progress: Callable[[ProgressEvent], None] | None = None,
    ) -> IndexStats:
        """Run Crash-Reconcile First, then incrementally index <ARCHIVE_ROOT> read-only."""
        started = time.monotonic()
        with self.guardrails.acquire_flock():
            self.reconciler.reconcile_all()
            existing = {item.path: item for item in self.db.list_archive_items()}
            seen_paths: set[str] = set()
            new_indexed = 0
            skipped_unchanged = 0
            corrupt_logged = 0
            now = utc_now_iso()

            walked = list(self.archive_fs.walk_archive())
            media_entries = [
                (rel, abs_p, st)
                for rel, abs_p, st in walked
                if Path(rel).suffix.lower() in ALLOWED_MEDIA_EXTS
            ]
            total_files = len(media_entries)

            with self.db.transaction():
                for idx, (rel_path, abs_p, st) in enumerate(media_entries, start=1):
                    seen_paths.add(rel_path)
                    prev = existing.get(rel_path)
                    if (
                        prev is not None
                        and prev.size == st.st_size
                        and prev.mtime == st.st_mtime_ns
                    ):
                        skipped_unchanged += 1
                        continue

                    if on_progress is not None:
                        on_progress(
                            ProgressEvent(
                                stage="index_archive",
                                processed_count=idx,
                                total_count=total_files,
                                current_item=rel_path,
                                message=f"Indexing archive file: {rel_path}",
                            )
                        )

                    ext = abs_p.suffix.lower()
                    media_type: MediaType = "video" if ext in VIDEO_EXTS else "photo"
                    try:
                        sha = self.archive_fs.sha256_file(rel_path)
                        is_unreadable = False
                        error_note = None
                    except VolumeIOError:
                        raise
                    except (OSError, PolicyError) as exc:
                        sha = ""
                        is_unreadable = True
                        error_note = str(exc)
                        corrupt_logged += 1

                    record = ArchiveItemRecord(
                        path=rel_path,
                        media_type=media_type,
                        format_ext=ext,
                        size=st.st_size,
                        mtime=st.st_mtime_ns,
                        original_sha256=sha,
                        date_precision="legacy_unparsed",
                        date_source="archive_path",
                        is_unreadable=is_unreadable,
                        error_note=error_note,
                        updated_at=now,
                    )
                    self.db.upsert_archive_item(record)
                    if not is_unreadable:
                        new_indexed += 1

                stale_paths = [p for p in existing if p not in seen_paths]
                pruned_deleted = self.db.delete_archive_items_by_paths(stale_paths)
                if new_indexed > 0 or pruned_deleted > 0 or corrupt_logged > 0:
                    index_version = self.db.increment_index_version(last_scan_at=now)
                else:
                    self.db.update_last_scan_at(now)
                    index_version = self.db.get_index_metadata().index_version

            return IndexStats(
                total_files=total_files,
                new_indexed=new_indexed,
                skipped_unchanged=skipped_unchanged,
                pruned_deleted=pruned_deleted,
                corrupt_logged=corrupt_logged,
                duration_sec=round(time.monotonic() - started, 4),
                index_version=index_version,
            )

    def _effective_config(self, batch_tz: str | None) -> RuntimeConfig:
        if batch_tz is None:
            return self.config
        parse_timezone_spec(batch_tz)
        return RuntimeConfig(
            archive_root=self.config.archive_root,
            staging_root=self.config.staging_root,
            data_dir=self.config.data_dir,
            batch_tz=batch_tz,
        )

    def plan_inbox_ingest(
        self,
        batch_tz: str | None = None,
        on_progress: Callable[[ProgressEvent], None] | None = None,
    ) -> DryRunPlan:
        """Acquire .agent.lock, reconcile, run read-only planning, and release lock."""
        effective_cfg = self._effective_config(batch_tz)
        with self.guardrails.acquire_flock():
            self.reconciler.reconcile_all()
            return plan_inbox(
                config=effective_cfg,
                db=self.db,
                guardrails=self.guardrails,
                exiftool=self.exiftool,
                on_progress=on_progress,
            )

    def list_needs_date(
        self,
        filter_criteria: NeedsDateFilter | None = None,
        on_progress: Callable[[ProgressEvent], None] | None = None,
    ) -> NeedsDateBatch:
        """List active NEEDS_DATE items from staging_journal."""
        criteria = filter_criteria or NeedsDateFilter()
        batch = filter_needs_date_items(self.db, criteria)
        if on_progress is not None:
            on_progress(
                ProgressEvent(
                    stage="list_needs_date",
                    processed_count=len(batch.items),
                    total_count=len(batch.items),
                    current_item=None,
                    message=f"Found {len(batch.items)} items in _needs_date.",
                )
            )
        return batch

    def plan_needs_date_resolution(
        self,
        selection: NeedsDateFilter,
        resolution: NeedsDateResolution,
        batch_tz: str | None = None,
        on_progress: Callable[[ProgressEvent], None] | None = None,
    ) -> DryRunPlan:
        """Acquire .agent.lock, reconcile, validate NeedsDate resolution, and emit DryRunPlan."""
        effective_cfg = self._effective_config(batch_tz)
        with self.guardrails.acquire_flock():
            self.reconciler.reconcile_all()
            batch = filter_needs_date_items(self.db, selection)
            return plan_reentry(
                config=effective_cfg,
                db=self.db,
                guardrails=self.guardrails,
                batch=batch,
                resolution=resolution,
                on_progress=on_progress,
            )

    def execute_plan(
        self,
        plan_token: str,
        on_progress: Callable[[ProgressEvent], None] | None = None,
    ) -> ExecutionResult:
        """Acquire .agent.lock, reconcile, verify staleness, and execute Stage 8 atomically."""
        with self.guardrails.acquire_flock():
            self.reconciler.reconcile_all()
            plan = self.guardrails.verify_and_lock_plan(self.db, plan_token)
            return self.tx_manager.execute(plan, on_progress=on_progress)
