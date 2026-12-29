"""Headless PhotoLibraryCore Facade (TECH_SPEC §3.1, ADR-003, SIMP-002)."""

from __future__ import annotations

import os
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping
from concurrent.futures import ProcessPoolExecutor
from contextlib import AbstractContextManager, nullcontext, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from photo_library_agent.config import RuntimeConfig, parse_timezone_spec
from photo_library_agent.contracts import (
    ArchiveItemRecord,
    DatePrecision,
    DateSource,
    DryRunPlan,
    ExecutionResult,
    IndexStats,
    MediaType,
    NeedsDateBatch,
    NeedsDateFilter,
    NeedsDateResolution,
    PendingPreferenceChange,
    PreferenceChangeItem,
    PreferenceSnapshot,
    PreferenceUpdatedBy,
    ProgressEvent,
    ReconcileReport,
    normalize_nfc,
)
from photo_library_agent.db.store import LibraryDB, utc_now_iso
from photo_library_agent.errors import PolicyError, VolumeIOError
from photo_library_agent.guardrails.policy import DEFAULT_PREFERENCES, GuardrailsPolicy
from photo_library_agent.pipeline.crash_reconcile import CrashReconcileService
from photo_library_agent.pipeline.naming import UKRAINIAN_MONTHS, is_safe_regular_file
from photo_library_agent.pipeline.planner import (
    filter_needs_date_items,
    plan_inbox,
    plan_reentry,
)
from photo_library_agent.pipeline.stage1_hygiene import PipelineCandidate
from photo_library_agent.pipeline.stage2_dedup import compute_exif_completeness_score
from photo_library_agent.pipeline.stage5_dates import (
    extract_candidate_date,
    validate_needs_date_resolution_args,
)
from photo_library_agent.pipeline.stage8_execute import StagingTxManager
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.fs_tx import ReadOnlyArchiveFS
from photo_library_agent.tools.magic_bytes import (
    ALLOWED_MEDIA_EXTS,
    PHOTO_EXTS,
    RAW_EXTS,
    VIDEO_EXTS,
)
from photo_library_agent.tools.media_decoder import (
    PHASH_ALGO_VERSION,
    DecodedImageInfo,
    DecodedPhashInfo,
    decode_phash_batch,
    decode_pixel_hashes_batch,
    extract_raw_previews_and_phashes_batch,
    is_pixel_hash_supported,
    open_decode_pool,
    uint64_to_int64,
)
from photo_library_agent.tools.vlm_provider import (
    LocalModelProvider,
    OllamaModelAdapter,
    VLMProviderError,
)

_INDEX_CHUNK_SIZE = 256

_CANON_EXACT_RE = re.compile(
    r"^(?P<y>\d{4})/(?P<mm>\d{2}) (?P<mname>[^/]+)/(?P<yd>\d{4})-(?P<md>\d{2})-(?P<dd>\d{2})/"
    r"(?P=yd)-(?P=md)-(?P=dd) \((?P<H>\d{2})-(?P<M>\d{2})-(?P<S>\d{2})\)(?:_\d{2,})?\.[^/]+$"
)
_CANON_MONTH_RE = re.compile(
    r"^(?P<y>\d{4})/(?P<mm>\d{2}) (?P<mname>[^/]+)/"
    r"(?P=y)-(?P=mm) \((?P<seq>\d{4,})\)(?:_\d{2,})?\.[^/]+$"
)
_CANON_YEAR_RE = re.compile(r"^(?P<y>\d{4})/(?P=y) \((?P<seq>\d{4,})\)(?:_\d{2,})?\.[^/]+$")


def _parse_canonical_archive_path(
    rel_posix: str,
) -> tuple[DatePrecision, str | None, int | None, str | None, datetime | None]:
    """Parse canonical archive path into precision, cursor key, counter, scope, path_dt."""
    nfc = normalize_nfc(rel_posix)
    m_exact = _CANON_EXACT_RE.match(nfc)
    if m_exact:
        y, mm, mname = int(m_exact.group("y")), int(m_exact.group("mm")), m_exact.group("mname")
        yd, md, dd = int(m_exact.group("yd")), int(m_exact.group("md")), int(m_exact.group("dd"))
        H, M, S = int(m_exact.group("H")), int(m_exact.group("M")), int(m_exact.group("S"))
        if UKRAINIAN_MONTHS.get(mm) == f"{mm:02d} {mname}" and yd == y and md == mm:
            try:
                path_dt = datetime(y, mm, dd, H, M, S)
                return "exact", None, None, None, path_dt
            except ValueError:
                pass

    m_month = _CANON_MONTH_RE.match(nfc)
    if m_month:
        y, mm, mname = int(m_month.group("y")), int(m_month.group("mm")), m_month.group("mname")
        if UKRAINIAN_MONTHS.get(mm) == f"{mm:02d} {mname}" and 1 <= mm <= 12:
            seq = int(m_month.group("seq"))
            key = f"{y:04d}-{mm:02d}"
            return "month_approx", key, seq, key, None

    m_year = _CANON_YEAR_RE.match(nfc)
    if m_year:
        y = int(m_year.group("y"))
        seq = int(m_year.group("seq"))
        key = f"{y:04d}"
        return "year_approx", key, seq, key, None

    return "legacy_unparsed", None, None, None, None


class PhotoLibraryCore:
    """Single typed facade enforcing GuardrailsPolicy and Crash-Reconcile First."""

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        db: LibraryDB | None = None,
        exiftool: ExifToolBatchAdapter | None = None,
        vlm_provider: LocalModelProvider | None = None,
    ) -> None:
        self.config = config
        self.guardrails = GuardrailsPolicy(config)
        self._owns_db = db is None
        self._owns_exiftool = exiftool is None
        self.db = db or LibraryDB(config.db_path)
        self.exiftool = exiftool or ExifToolBatchAdapter()
        if vlm_provider is not None:
            self.vlm_provider: LocalModelProvider | None = vlm_provider
        elif config.vlm_enabled:
            self.vlm_provider = OllamaModelAdapter(
                base_url=config.vlm_base_url,
                model=config.vlm_model,
                timeout_sec=config.vlm_timeout_sec,
            )
        else:
            self.vlm_provider = None
        self.archive_fs = ReadOnlyArchiveFS(config.resolved_archive_root)
        self.reconciler = CrashReconcileService(config, self.db)
        self.tx_manager = StagingTxManager(config, self.db, self.exiftool)
        self._pending_preferences: dict[str, PendingPreferenceChange] = {}

    def _unload_vlm_safely(self) -> None:
        """Unload active Ollama model weights before heavy indexing/decoding (ADR-005)."""
        if self.vlm_provider is None:
            return
        # Offline or stopped daemon must never block indexing or deterministic planning.
        with suppress(VLMProviderError):
            self.vlm_provider.unload_model()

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
        *,
        backfill_phash: bool = False,
    ) -> IndexStats:
        """Run Crash-Reconcile First, then incrementally index <ARCHIVE_ROOT> read-only (UC-10)."""
        started = time.monotonic()
        with self.guardrails.acquire_flock():
            self._unload_vlm_safely()
            self.reconciler.reconcile_all()
            now = utc_now_iso()

            walked = list(self.archive_fs.walk_archive())
            walked_abs_by_rel: dict[str, Path] = {}
            media_entries: list[tuple[str, Path, os.stat_result]] = []
            xmp_abs_by_rel: dict[str, Path] = {}
            for rel, abs_p, st in walked:
                ext = Path(rel).suffix.lower()
                if ext in ALLOWED_MEDIA_EXTS:
                    media_entries.append((rel, abs_p, st))
                    walked_abs_by_rel[rel] = abs_p
                elif ext == ".xmp":
                    xmp_abs_by_rel[rel] = abs_p

            total_files = len(media_entries)
            with self.db.transaction():
                if backfill_phash:
                    meta = self.db.get_index_metadata()
                    if meta.perceptual_hash_algo_version != PHASH_ALGO_VERSION:
                        self.db.reset_perceptual_hashes_for_algo(PHASH_ALGO_VERSION)
                existing = {item.path: item for item in self.db.list_archive_items()}
                seen_paths: set[str] = set()
                new_indexed = 0
                skipped_unchanged = 0
                corrupt_logged = 0
                newly_indexed_paths: set[str] = set()

                changed_entries: list[
                    tuple[str, Path, os.stat_result, ArchiveItemRecord | None, bool]
                ] = []
                for rel_path, abs_p, st in media_entries:
                    seen_paths.add(rel_path)
                    prev = existing.get(rel_path)
                    has_xmp = f"{rel_path}.xmp" in xmp_abs_by_rel
                    unchanged_media = (
                        prev is not None
                        and prev.size == st.st_size
                        and prev.mtime == st.st_mtime_ns
                    )
                    xmp_presence_matches = (prev is not None) and (
                        (prev.xmp_sha256 is not None) == has_xmp
                    )
                    if unchanged_media and xmp_presence_matches:
                        skipped_unchanged += 1
                    else:
                        changed_entries.append((rel_path, abs_p, st, prev, has_xmp))

                total_changed = len(changed_entries)
                processed_idx = 0
                needs_pool = total_changed > 8 or (
                    backfill_phash
                    and (
                        len(self.db.list_archive_photo_paths_missing_phash()) > 8
                        or len(self.db.list_needs_date_missing_phash()) > 8
                    )
                )
                pool_cm: AbstractContextManager[ProcessPoolExecutor | None] = (
                    open_decode_pool() if needs_pool else nullcontext(None)
                )
                with pool_cm as decode_pool:
                    for chunk_start in range(0, total_changed, _INDEX_CHUNK_SIZE):
                        chunk = changed_entries[chunk_start : chunk_start + _INDEX_CHUNK_SIZE]
                        chunk_to_exiftool = [
                            abs_p
                            for _rel, abs_p, _st, prev, _has_xmp in chunk
                            if prev is None
                            or prev.size != _st.st_size
                            or prev.mtime != _st.st_mtime_ns
                        ]
                        et_tags: dict[Path, dict[str, object]] = {}
                        et_errs: dict[Path, Exception] = {}
                        if chunk_to_exiftool:
                            raw_tags, raw_errs = self.exiftool.read_tags_batch(chunk_to_exiftool)
                            et_tags = {p: dict(t) for p, t in raw_tags.items()}
                            et_errs = dict(raw_errs)

                        chunk_to_pixel = [
                            abs_p
                            for _rel, abs_p, st, prev, _has_xmp in chunk
                            if (
                                prev is None
                                or prev.size != st.st_size
                                or prev.mtime != st.st_mtime_ns
                            )
                            and abs_p not in et_errs
                            and is_pixel_hash_supported(abs_p.suffix.lower())
                        ]
                        pixel_map = (
                            decode_pixel_hashes_batch(
                                chunk_to_pixel, include_phash=backfill_phash, pool=decode_pool
                            )
                            if chunk_to_pixel
                            else {}
                        )

                        for rel_path, abs_p, st, prev, has_xmp in chunk:
                            processed_idx += 1
                            if on_progress is not None:
                                on_progress(
                                    ProgressEvent(
                                        stage="index_archive",
                                        processed_count=processed_idx,
                                        total_count=total_changed,
                                        current_item=rel_path,
                                        message=f"Indexing archive file: {rel_path}",
                                    )
                                )

                            file_size = int(st.st_size)
                            file_mtime = int(st.st_mtime_ns)
                            ext = abs_p.suffix.lower()
                            media_type: MediaType = "video" if ext in VIDEO_EXTS else "photo"
                            xmp_sha: str | None = None
                            if has_xmp:
                                xmp_abs_p = xmp_abs_by_rel[f"{rel_path}.xmp"]
                                try:
                                    xmp_sha = self.archive_fs.sha256_path(xmp_abs_p)
                                except VolumeIOError:
                                    raise
                                except (OSError, PolicyError):
                                    xmp_sha = None

                            # Fast XMP-only change update if media bytes stayed identical
                            if (
                                prev is not None
                                and prev.size == file_size
                                and prev.mtime == file_mtime
                            ):
                                self.db.upsert_archive_item(
                                    prev.model_copy(
                                        update={"xmp_sha256": xmp_sha, "updated_at": now}
                                    )
                                )
                                if prev.is_unreadable:
                                    corrupt_logged += 1
                                else:
                                    new_indexed += 1
                                    newly_indexed_paths.add(rel_path)
                                continue

                            try:
                                sha = self.archive_fs.sha256_path(abs_p)
                            except VolumeIOError:
                                raise
                            except (OSError, PolicyError) as exc:
                                sha = ""
                                prec, _fk, cseq, _exp, _pdt = _parse_canonical_archive_path(
                                    rel_path
                                )
                                self.db.upsert_archive_item(
                                    ArchiveItemRecord(
                                        path=rel_path,
                                        media_type=media_type,
                                        format_ext=ext,
                                        size=file_size,
                                        mtime=file_mtime,
                                        original_sha256=sha,
                                        xmp_sha256=xmp_sha,
                                        date_precision=prec,
                                        date_source="archive_path",
                                        counter_seq=cseq,
                                        is_unreadable=True,
                                        error_note=str(exc),
                                        updated_at=now,
                                    )
                                )
                                corrupt_logged += 1
                                continue

                            is_unreadable = False
                            error_note: str | None = None
                            pixel_hash: str | None = None
                            perceptual_hash: int | None = None
                            width: int | None = None
                            height: int | None = None
                            exif_make: str | None = None
                            exif_model: str | None = None
                            exif_score = 0
                            content_id: str | None = None
                            orig_exif_date: str | None = None
                            resolved_ts: str | None = None

                            if abs_p in et_errs:
                                is_unreadable = True
                                error_note = str(et_errs[abs_p])
                            elif is_pixel_hash_supported(ext) and abs_p in pixel_map:
                                p_res = pixel_map[abs_p]
                                if isinstance(p_res, DecodedImageInfo):
                                    pixel_hash = p_res.pixel_hash
                                    width = p_res.width
                                    height = p_res.height
                                    if p_res.perceptual_hash_u64 is not None:
                                        perceptual_hash = uint64_to_int64(p_res.perceptual_hash_u64)
                                else:
                                    is_unreadable = True
                                    error_note = str(p_res)

                            tags = et_tags.get(abs_p, {})
                            if not is_unreadable and tags:
                                cand_view = PipelineCandidate(
                                    item_id=rel_path,
                                    scope="inbox",
                                    source_path=abs_p,
                                    current_path=abs_p,
                                    original_inbox_folder=".",
                                    file_size=file_size,
                                    mtime_ns=file_mtime,
                                    media_type=media_type,
                                    format_ext=ext,
                                    original_sha256=sha,
                                    width=width,
                                    height=height,
                                )
                                cand_view.populate_exif_fields(tags)
                                width = cand_view.width
                                height = cand_view.height
                                exif_make = cand_view.exif_make
                                exif_model = cand_view.exif_model
                                content_id = cand_view.content_identifier
                                ext_info = extract_candidate_date(
                                    cand_view, batch_tz=self.config.batch_tz
                                )
                                orig_exif_date = ext_info.original_exif_date
                                if ext_info.resolved_local is not None:
                                    resolved_ts = ext_info.resolved_local.isoformat()
                                exif_score = compute_exif_completeness_score(
                                    tags,
                                    has_valid_dto=ext_info.has_valid_dto_for_exif_score,
                                    gps_coords=cand_view.gps_coords,
                                )

                            prec, _fk, cseq, _exp, path_dt = _parse_canonical_archive_path(rel_path)
                            dsrc: DateSource = "archive_path"
                            approx_bucket = None
                            if prev is not None:
                                if prev.date_precision == "day_approx" and prec == "exact":
                                    prec = "day_approx"
                                    approx_bucket = prev.approx_bucket
                                elif (
                                    prev.date_precision in {"filename_parsed", "shifted_clock"}
                                    and prec == "exact"
                                ):
                                    prec = prev.date_precision
                                if prev.date_source and prev.date_source != "archive_path":
                                    dsrc = prev.date_source
                            if resolved_ts is None and path_dt is not None:
                                tz = parse_timezone_spec(self.config.batch_tz)
                                resolved_ts = path_dt.replace(tzinfo=tz).isoformat()

                            record = ArchiveItemRecord(
                                path=rel_path,
                                media_type=media_type,
                                format_ext=ext,
                                size=file_size,
                                mtime=file_mtime,
                                width=width,
                                height=height,
                                original_sha256=sha,
                                post_edit_sha256=prev.post_edit_sha256 if prev else None,
                                xmp_sha256=xmp_sha,
                                pixel_hash=pixel_hash,
                                perceptual_hash=perceptual_hash,
                                exif_make=exif_make,
                                exif_model=exif_model,
                                exif_completeness_score=exif_score,
                                content_identifier=content_id,
                                original_exif_date=orig_exif_date,
                                date_precision=prec,
                                date_source=dsrc,
                                approx_bucket=approx_bucket,
                                resolved_timestamp=resolved_ts,
                                counter_seq=cseq,
                                is_unreadable=is_unreadable,
                                error_note=error_note,
                                updated_at=now,
                            )
                            self.db.upsert_archive_item(record)
                            if is_unreadable:
                                corrupt_logged += 1
                            else:
                                new_indexed += 1
                                newly_indexed_paths.add(rel_path)

                    stale_paths = [p for p in existing if p not in seen_paths]
                    pruned_deleted = self.db.delete_archive_items_by_paths(stale_paths)

                    backfilled_archive = 0
                    if backfill_phash:
                        backfilled_archive, backfill_corrupt, marked_unreadable_paths = (
                            self._backfill_missing_phashes(
                                now=now,
                                walked_abs_by_rel=walked_abs_by_rel,
                                on_progress=on_progress,
                                decode_pool=decode_pool,
                            )
                        )
                        corrupt_logged += backfill_corrupt
                        new_indexed -= len(marked_unreadable_paths & newly_indexed_paths)

                # Update monotonic folder_cursors across surviving archive counter files (UC-10)
                if (
                    new_indexed > 0
                    or corrupt_logged > 0
                    or pruned_deleted > 0
                    or backfilled_archive > 0
                ):
                    self._sync_folder_cursors_from_archive()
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

    def _backfill_missing_phashes(
        self,
        *,
        now: str,
        walked_abs_by_rel: Mapping[str, Path],
        on_progress: Callable[[ProgressEvent], None] | None,
        decode_pool: ProcessPoolExecutor | None = None,
    ) -> tuple[int, int, set[str]]:
        """Populate phash_dct64_v1 on archive_items & NEEDS_DATE rows without hashing SHA."""
        missing_archive = self.db.list_archive_photo_paths_missing_phash()
        missing_nd = [
            row
            for row in self.db.list_needs_date_missing_phash()
            if Path(row.current_path).suffix.lower() in PHOTO_EXTS
        ]
        total_targets = len(missing_archive) + len(missing_nd)
        if total_targets == 0:
            return 0, 0, set()

        backfilled_archive = 0
        corrupt_logged = 0
        marked_unreadable: set[str] = set()
        processed = 0

        for chunk_start in range(0, len(missing_archive), _INDEX_CHUNK_SIZE):
            chunk = missing_archive[chunk_start : chunk_start + _INDEX_CHUNK_SIZE]
            self_paths: list[tuple[str, Path]] = []
            raw_paths: list[tuple[str, Path]] = []
            for rel_path, ext in chunk:
                abs_p = walked_abs_by_rel.get(rel_path) or self.archive_fs.resolve_readonly_path(
                    rel_path
                )
                if ext.lower() in RAW_EXTS:
                    raw_paths.append((rel_path, abs_p))
                elif is_pixel_hash_supported(ext):
                    self_paths.append((rel_path, abs_p))

            phash_map = (
                decode_phash_batch([abs_p for _rel, abs_p in self_paths], pool=decode_pool)
                if self_paths
                else {}
            )
            updates: list[tuple[int | None, str]] = []
            for rel_path, abs_p in self_paths:
                res = phash_map[abs_p]
                if isinstance(res, DecodedPhashInfo):
                    updates.append((uint64_to_int64(res.perceptual_hash_u64), rel_path))
                    backfilled_archive += 1
                else:
                    self.db.mark_archive_item_unreadable(rel_path, str(res), updated_at=now)
                    marked_unreadable.add(rel_path)
                    corrupt_logged += 1

            raw_res_map = (
                extract_raw_previews_and_phashes_batch(
                    [abs_p for _rel, abs_p in raw_paths], exiftool=self.exiftool
                )
                if raw_paths
                else {}
            )
            for rel_path, abs_p in raw_paths:
                raw_info = raw_res_map[abs_p]
                if isinstance(raw_info, Exception):
                    self.db.mark_archive_item_unreadable(rel_path, str(raw_info), updated_at=now)
                    marked_unreadable.add(rel_path)
                    corrupt_logged += 1
                elif raw_info is not None:
                    updates.append((uint64_to_int64(raw_info.perceptual_hash_u64), rel_path))
                    backfilled_archive += 1

            if updates:
                self.db.update_archive_perceptual_hashes_batch(updates)

            processed += len(chunk)
            if on_progress is not None:
                on_progress(
                    ProgressEvent(
                        stage="backfill_phash",
                        processed_count=processed,
                        total_count=total_targets,
                        current_item=chunk[-1][0],
                        message=f"Backfilling perceptual hashes ({processed}/{total_targets}).",
                    )
                )

        needs_date_root = self.config.needs_date_dir
        for chunk_start in range(0, len(missing_nd), _INDEX_CHUNK_SIZE):
            nd_chunk = missing_nd[chunk_start : chunk_start + _INDEX_CHUNK_SIZE]
            nd_self: list[tuple[str, Path]] = []
            nd_raw: list[tuple[str, Path]] = []
            for row in nd_chunk:
                cur_p = Path(row.current_path)
                ext = cur_p.suffix.lower()
                if not is_safe_regular_file(cur_p, needs_date_root):
                    continue
                if ext in RAW_EXTS:
                    nd_raw.append((row.item_id, cur_p))
                elif is_pixel_hash_supported(ext):
                    nd_self.append((row.item_id, cur_p))

            nd_map = (
                decode_phash_batch([p for _id, p in nd_self], pool=decode_pool) if nd_self else {}
            )
            nd_updates: list[tuple[int | None, str, str]] = []
            for item_id, cur_p in nd_self:
                res = nd_map[cur_p]
                if isinstance(res, DecodedPhashInfo):
                    nd_updates.append((uint64_to_int64(res.perceptual_hash_u64), now, item_id))
            nd_raw_map = (
                extract_raw_previews_and_phashes_batch(
                    [p for _id, p in nd_raw], exiftool=self.exiftool
                )
                if nd_raw
                else {}
            )
            for item_id, cur_p in nd_raw:
                raw_info = nd_raw_map[cur_p]
                if isinstance(raw_info, Exception):
                    # index_archive stays read-only; Stage 5b/6b isolates NEEDS_DATE.
                    continue
                if raw_info is not None:
                    nd_updates.append((uint64_to_int64(raw_info.perceptual_hash_u64), now, item_id))

            if nd_updates:
                self.db.update_staging_journal_perceptual_hashes_batch(nd_updates)

            processed += len(nd_chunk)
            if on_progress is not None:
                on_progress(
                    ProgressEvent(
                        stage="backfill_phash",
                        processed_count=processed,
                        total_count=total_targets,
                        current_item=nd_chunk[-1].current_path,
                        message=f"Backfilling perceptual hashes ({processed}/{total_targets}).",
                    )
                )

        return backfilled_archive, corrupt_logged, marked_unreadable

    def _sync_folder_cursors_from_archive(self) -> None:
        max_seq_by_key: dict[str, int] = defaultdict(int)
        best_anchor_by_key: dict[str, tuple[str, str]] = {}

        for item in self.db.list_approx_archive_items():
            prec, fk, cseq, expected_ym, _ = _parse_canonical_archive_path(item.path)
            if fk is None or cseq is None or prec not in {"month_approx", "year_approx"}:
                continue
            max_seq_by_key[fk] = max(max_seq_by_key[fk], cseq)
            if not item.is_unreadable and item.resolved_timestamp and expected_ym:
                try:
                    dt = datetime.fromisoformat(item.resolved_timestamp)
                except ValueError:
                    continue
                matches_scope = (
                    prec == "month_approx" and f"{dt.year:04d}-{dt.month:02d}" == expected_ym
                ) or (prec == "year_approx" and f"{dt.year:04d}" == expected_ym)
                if matches_scope:
                    cand_anchor = (dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S"))
                    prev_anchor = best_anchor_by_key.get(fk)
                    if prev_anchor is None or cand_anchor > prev_anchor:
                        best_anchor_by_key[fk] = cand_anchor

        for fk, seq in max_seq_by_key.items():
            anchor = best_anchor_by_key.get(fk)
            if anchor is None:
                default_date = f"{fk}-01" if len(fk) == 7 else f"{fk}-01-01"
                anchor = (default_date, "08:59:50")
            self.db.upsert_folder_cursor_monotonic(
                folder_key=fk,
                anchor_date=anchor[0],
                anchor_time=anchor[1],
                max_counter_seq=seq,
            )

    def _effective_config(self, batch_tz: str | None) -> RuntimeConfig:
        if batch_tz is None:
            return self.config
        parse_timezone_spec(batch_tz)
        return self.config.model_copy(update={"batch_tz": batch_tz})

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
                vlm_provider=self.vlm_provider,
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

    def get_preferences(self) -> PreferenceSnapshot:
        """Read resolved M1.2 preferences clamped safely inside Guardrails bounds (ADR-003)."""
        return GuardrailsPolicy.resolve_preference_snapshot(self.db.list_preference_rows())

    def propose_preference_change(
        self,
        key: str,
        value: float | None = None,
        reset: bool = False,
    ) -> PendingPreferenceChange:
        """Validate a preference mutation synchronously without writing SQLite (DEC-050)."""
        snap = self.get_preferences()
        now = datetime.now(UTC)
        expires = now + timedelta(minutes=30)
        token = f"pref_{uuid.uuid4().hex}"

        if reset:
            if value is not None:
                raise PolicyError("Cannot pass a numeric value when reset=True.")
            if key == "all":
                changes = [
                    PreferenceChangeItem(
                        key=pref_key,
                        previous_value=float(getattr(snap, pref_key)),
                        proposed_value=float(default_val),
                    )
                    for pref_key, default_val in DEFAULT_PREFERENCES.items()
                ]
                proposal = PendingPreferenceChange(
                    proposal_token=token,
                    key="all",
                    previous_value=None,
                    proposed_value=None,
                    reset=True,
                    changes=changes,
                    created_at=now,
                    expires_at=expires,
                )
            else:
                typed_key = GuardrailsPolicy.validate_preference_key(key)
                prev_val = float(getattr(snap, typed_key))
                def_val = float(DEFAULT_PREFERENCES[typed_key])
                proposal = PendingPreferenceChange(
                    proposal_token=token,
                    key=typed_key,
                    previous_value=prev_val,
                    proposed_value=def_val,
                    reset=True,
                    changes=[
                        PreferenceChangeItem(
                            key=typed_key,
                            previous_value=prev_val,
                            proposed_value=def_val,
                        )
                    ],
                    created_at=now,
                    expires_at=expires,
                )
        else:
            if value is None:
                raise PolicyError("A numeric value is required when reset=False.")
            typed_key, validated_val = GuardrailsPolicy.validate_preference_write(key, value)
            prev_val = float(getattr(snap, typed_key))
            proposal = PendingPreferenceChange(
                proposal_token=token,
                key=typed_key,
                previous_value=prev_val,
                proposed_value=validated_val,
                reset=False,
                changes=[
                    PreferenceChangeItem(
                        key=typed_key,
                        previous_value=prev_val,
                        proposed_value=validated_val,
                    )
                ],
                created_at=now,
                expires_at=expires,
            )

        # Prune expired proposals cleanly and cap in-memory pending entries.
        self._pending_preferences = {
            tok: p for tok, p in self._pending_preferences.items() if p.expires_at > now
        }
        while len(self._pending_preferences) >= 128:
            oldest_tok = next(iter(self._pending_preferences))
            self._pending_preferences.pop(oldest_tok, None)
        self._pending_preferences[token] = proposal
        return proposal

    def cancel_preference_change(self, proposal_token: str) -> None:
        """Discard a pending preference proposal immediately on user decline (SEC-004)."""
        self._pending_preferences.pop(proposal_token, None)

    def commit_preference_change(
        self,
        proposal_token: str,
        actor: PreferenceUpdatedBy,
    ) -> PreferenceSnapshot:
        """Persist a previously validated preference proposal after confirmation (DEC-050)."""
        if actor not in {"cli", "agent_confirmed"}:
            raise PolicyError(f"Unauthorized preference commit actor: {actor!r}.")
        proposal = self._pending_preferences.get(proposal_token)
        if proposal is None:
            raise PolicyError(
                f"Unknown or already consumed preference proposal token: {proposal_token}"
            )
        if datetime.now(UTC) > proposal.expires_at:
            self._pending_preferences.pop(proposal_token, None)
            raise PolicyError(f"Preference proposal token {proposal_token} has expired.")

        with self.guardrails.acquire_flock():
            if proposal.reset:
                if proposal.key == "all":
                    self.db.clear_preference_rows()
                else:
                    self.db.delete_preference_row(proposal.key)
            else:
                if proposal.key == "all" or proposal.proposed_value is None:
                    raise PolicyError("Invalid non-reset preference proposal state.")
                typed_key, validated_val = GuardrailsPolicy.validate_preference_write(
                    proposal.key, proposal.proposed_value
                )
                self.db.upsert_preference_row(typed_key, validated_val, updated_by=actor)

            self._pending_preferences.pop(proposal_token, None)
            return self.get_preferences()

    def get_pending_dry_run_plan(self, plan_token: str) -> DryRunPlan | None:
        """Read-only lookup of a valid, non-expired, non-drifted PENDING DryRunPlan."""
        record = self.db.get_dry_run_plan(plan_token)
        if record is None or record.status != "PENDING":
            return None
        try:
            plan = DryRunPlan.model_validate_json(record.plan_payload_json)
        except ValueError:
            return None
        if (
            plan.plan_token != record.plan_token
            or plan.mode != record.mode
            or plan.index_version != record.index_version
        ):
            return None
        exp = plan.expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if datetime.now(UTC) > exp:
            return None
        if self.db.get_index_metadata().index_version != plan.index_version:
            return None
        return plan

    def plan_needs_date_resolution(
        self,
        selection: NeedsDateFilter,
        resolution: NeedsDateResolution,
        batch_tz: str | None = None,
        on_progress: Callable[[ProgressEvent], None] | None = None,
    ) -> DryRunPlan:
        """Acquire .agent.lock, reconcile, validate NeedsDate resolution, and emit DryRunPlan."""
        effective_cfg = self._effective_config(batch_tz)
        validate_needs_date_resolution_args(resolution)
        with self.guardrails.acquire_flock():
            self.reconciler.reconcile_all()
            batch = filter_needs_date_items(self.db, selection)
            return plan_reentry(
                config=effective_cfg,
                db=self.db,
                guardrails=self.guardrails,
                exiftool=self.exiftool,
                batch=batch,
                resolution=resolution,
                vlm_provider=self.vlm_provider,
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
