"""Stage 1 Hygiene, Magic-Bytes + ExifTool Verification, Sidecar Binding & Shared DTOs."""

from __future__ import annotations

import os
import stat
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    ApproxBucket,
    CleanupAction,
    DatePrecision,
    DateSource,
    MediaType,
    PlannedAction,
    PlanWarning,
    ProgressEvent,
    ReviewBucket,
    StagingJournalRecord,
    is_os_junk,
    normalize_nfc,
    normalize_nfc_casefold,
)
from photo_library_agent.errors import PolicyError
from photo_library_agent.guardrails.policy import GuardrailsPolicy
from photo_library_agent.pipeline.naming import collect_existing_dir_keys, resolve_staging_path
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.fs_tx import AtomicFS
from photo_library_agent.tools.magic_bytes import (
    PHOTO_SELF_CONTAINED_EXTS,
    RAW_EXTS,
    VIDEO_EXTS,
    inspect_magic_bytes,
    verify_exiftool_container_match,
)


def first_scalar(value: object) -> object:
    """Unwrap single/list ExifTool -a JSON values into the first scalar value."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def get_tag(tags: Mapping[str, object], *keys: str) -> object:
    """Return first present non-None scalar tag value matching keys in priority order."""
    for key in keys:
        if key in tags:
            val = first_scalar(tags[key])
            if val is not None:
                return val
    return None


def clean_tag_str(value: object) -> str | None:
    """Normalize ExifTool tag value to stripped string or None."""
    val = first_scalar(value)
    if val is None:
        return None
    text = str(val).strip()
    return text or None


def parse_gps_pair(tags: Mapping[str, object]) -> tuple[float, float] | None:
    """Extract valid non-(0.0, 0.0) signed (lat, lon) coordinates from ExifTool -n tags."""
    raw_lat = get_tag(tags, "Composite:GPSLatitude", "GPS:GPSLatitude", "EXIF:GPSLatitude")
    raw_lon = get_tag(tags, "Composite:GPSLongitude", "GPS:GPSLongitude", "EXIF:GPSLongitude")
    if raw_lat is None or raw_lon is None:
        return None
    try:
        lat = float(str(raw_lat))
        lon = float(str(raw_lon))
    except ValueError:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    if abs(lat) < 1e-7 and abs(lon) < 1e-7:
        return None
    return (lat, lon)


def extract_dimensions(tags: Mapping[str, object]) -> tuple[int | None, int | None]:
    """Extract numeric (width, height) preferring full-frame / main image tags."""
    pair_candidates = (
        ("SubIFD:ImageWidth", "SubIFD:ImageHeight"),
        ("ExifIFD:ExifImageWidth", "ExifIFD:ExifImageHeight"),
        ("File:ImageWidth", "File:ImageHeight"),
        ("PNG:ImageWidth", "PNG:ImageHeight"),
        ("QuickTime:ImageWidth", "QuickTime:ImageHeight"),
        ("RIFF:ImageWidth", "RIFF:ImageHeight"),
        ("IFD0:ImageWidth", "IFD0:ImageHeight"),
    )
    for w_key, h_key in pair_candidates:
        w_val = get_tag(tags, w_key)
        h_val = get_tag(tags, h_key)
        if w_val is not None and h_val is not None:
            try:
                w = int(float(str(w_val)))
                h = int(float(str(h_val)))
                if w > 0 and h > 0:
                    return w, h
            except ValueError:
                continue
    return None, None


def extract_duration_seconds(tags: Mapping[str, object]) -> float | None:
    """Extract numeric video duration in seconds from ExifTool -n tags."""
    raw = get_tag(
        tags,
        "QuickTime:Duration",
        "Track1:TrackDuration",
        "QuickTime:MediaDuration",
        "Composite:Duration",
        "RIFF:Duration",
    )
    if raw is None:
        return None
    try:
        dur = float(str(raw))
        return dur if dur >= 0.0 else None
    except ValueError:
        return None


@dataclass
class PipelineCandidate:
    """Mutable working candidate flowing read-only through Stages 1-7b."""

    item_id: str
    scope: Literal["inbox", "needs_date"]
    source_path: Path
    current_path: Path
    original_inbox_folder: str
    file_size: int
    mtime_ns: int
    media_type: MediaType
    format_ext: str
    original_sha256: str
    xmp_source_path: Path | None = None
    xmp_sha256: str | None = None
    pixel_hash: str | None = None
    perceptual_hash: int | None = None
    width: int | None = None
    height: int | None = None
    tags: dict[str, object] = field(default_factory=dict)
    xmp_tags: dict[str, object] = field(default_factory=dict)
    exif_make: str | None = None
    exif_model: str | None = None
    serial_number: str | None = None
    exif_completeness_score: int = 0
    content_identifier: str | None = None
    duration_sec: float | None = None
    gps_coords: tuple[float, float] | None = None
    original_exif_date: str | None = None
    date_precision: DatePrecision | None = None
    date_source: DateSource | None = None
    approx_bucket: ApproxBucket | None = None
    resolved_timestamp: str | None = None
    target_tz: str | None = None
    pre_1995_confirmed: bool = False
    anomaly_reasons: list[str] = field(default_factory=list)
    requires_staged_write: bool = False
    blur_laplacian_score: float | None = None
    exposure_clip_ratio: float | None = None
    dark_ratio: float | None = None
    bright_ratio: float | None = None
    counter_seq: int | None = None
    target_path: Path | None = None
    xmp_target_path: Path | None = None
    quarantine_bucket: ReviewBucket | None = None
    quarantine_reason: str = ""
    richer_exif_for_phase2: bool = False
    needs_date_batch_id: str | None = None
    raw_journal_row: StagingJournalRecord | None = None
    is_needs_date_target: bool = False

    def populate_exif_fields(self, tags: Mapping[str, object]) -> None:
        """Populate cached camera/container metadata from ExifTool tags."""
        self.tags = dict(tags)
        self.exif_make = clean_tag_str(
            get_tag(
                tags,
                "IFD0:Make",
                "EXIF:Make",
                "QuickTime:Make",
                "Keys:Make",
                "UserData:Make",
            )
        )
        self.exif_model = clean_tag_str(
            get_tag(
                tags,
                "IFD0:Model",
                "EXIF:Model",
                "QuickTime:Model",
                "Keys:Model",
                "UserData:Model",
            )
        )
        self.serial_number = clean_tag_str(
            get_tag(
                tags,
                "ExifIFD:BodySerialNumber",
                "MakerNotes:InternalSerialNumber",
                "MakerNotes:SerialNumber",
                "EXIF:SerialNumber",
            )
        )
        self.content_identifier = clean_tag_str(
            get_tag(
                tags,
                "Apple:ContentIdentifier",
                "MakerNotes:ContentIdentifier",
                "QuickTime:ContentIdentifier",
                "Keys:ContentIdentifier",
            )
        )
        if self.media_type == "video":
            self.duration_sec = extract_duration_seconds(tags)
        self.gps_coords = parse_gps_pair(tags)
        if self.width is None or self.height is None:
            self.width, self.height = extract_dimensions(tags)


class StagingDestinationAllocator:
    """Tracks reserved NFC casefold paths across _needs_date/ and _review/* in a DryRunPlan."""

    def __init__(self, config: RuntimeConfig) -> None:
        self.config = config
        self.reserved_keys: set[str] = set()
        self._dir_cache: dict[Path, set[str]] = {}

    def _existing_for(self, dest_dir: Path) -> set[str]:
        if dest_dir not in self._dir_cache:
            self._dir_cache[dest_dir] = collect_existing_dir_keys(dest_dir)
        return self._dir_cache[dest_dir]

    def allocate_staging_pair(
        self,
        dest_dir: Path,
        media_filename: str,
        media_sha256: str,
        xmp_sha256: str | None = None,
    ) -> tuple[Path, Path | None]:
        """Allocate parent staging destination + normalized bound .xmp destination (AUD-008)."""
        media_dst = resolve_staging_path(
            dest_dir,
            media_filename,
            media_sha256,
            self.reserved_keys,
            existing_keys=self._existing_for(dest_dir),
        )
        if xmp_sha256 is None:
            return media_dst, None

        # AUD-008: normalize sidecar to <parent_staging_stem>.<parent_ext>.xmp
        normalized_xmp_name = f"{media_dst.name}.xmp"
        xmp_dst = resolve_staging_path(
            dest_dir,
            normalized_xmp_name,
            xmp_sha256,
            self.reserved_keys,
            existing_keys=self._existing_for(dest_dir),
        )
        return media_dst, xmp_dst

    def allocate_discarded_xmp(self, xmp_filename: str, xmp_sha256: str) -> Path:
        """Allocate discarded .xmp path in _review/unsupported/ keeping original name (DEC-040)."""
        unsupported_dir = self.config.review_bucket_dir("unsupported")
        return resolve_staging_path(
            unsupported_dir,
            xmp_filename,
            xmp_sha256,
            self.reserved_keys,
            existing_keys=self._existing_for(unsupported_dir),
        )

    def allocate_quarantine_for_candidate(
        self,
        cand: PipelineCandidate,
        bucket: ReviewBucket,
        reason: str,
    ) -> PlannedAction:
        """Assign quarantine target (+ normalized bound .xmp) and emit PlannedAction."""
        bucket_dir = self.config.review_bucket_dir(bucket)
        media_dst, xmp_dst = self.allocate_staging_pair(
            bucket_dir,
            cand.current_path.name,
            cand.original_sha256,
            cand.xmp_sha256 if cand.xmp_source_path is not None else None,
        )
        cand.quarantine_bucket = bucket
        cand.quarantine_reason = reason
        cand.target_path = media_dst
        cand.xmp_target_path = xmp_dst
        return PlannedAction(
            item_id=cand.item_id,
            item_type="MEDIA",
            source_path=str(cand.source_path),
            current_path=str(cand.current_path),
            target_path=str(media_dst),
            xmp_source_path=str(cand.xmp_source_path) if cand.xmp_source_path else None,
            xmp_target_path=str(xmp_dst) if xmp_dst else None,
            planned_action="QUARANTINE",
            review_bucket=bucket,
            needs_date_batch_id=cand.needs_date_batch_id,
            original_inbox_folder=cand.original_inbox_folder,
            anomaly_reasons=list(cand.anomaly_reasons),
            pre_1995_confirmed=cand.pre_1995_confirmed,
            richer_exif_for_phase2=cand.richer_exif_for_phase2,
            original_sha256=cand.original_sha256,
            original_xmp_sha256=cand.xmp_sha256,
            file_size=cand.file_size,
            pixel_hash=cand.pixel_hash,
            perceptual_hash=cand.perceptual_hash,
            width=cand.width,
            height=cand.height,
            exif_make=cand.exif_make,
            exif_model=cand.exif_model,
            exif_completeness_score=cand.exif_completeness_score,
            content_identifier=cand.content_identifier,
            original_exif_date=cand.original_exif_date,
            date_precision=cand.date_precision,
            date_source=cand.date_source,
            approx_bucket=cand.approx_bucket,
            resolved_timestamp=cand.resolved_timestamp,
            counter_seq=cand.counter_seq,
            requires_staged_write=False,
            media_type=cand.media_type,
            format_ext=cand.format_ext,
            target_tz=cand.target_tz,
            reason=reason,
        )


@dataclass
class Stage1Result:
    """Output of Stage 1 inbox hygiene, validation, and sidecar binding."""

    candidates: list[PipelineCandidate]
    review_actions: list[PlannedAction]
    cleanup_actions: list[CleanupAction]
    warnings: list[PlanWarning]


def _pick_exact_sidecar(
    media_name: str,
    exact_xmp_pool: dict[str, list[Path]],
    consumed_xmps: set[Path],
) -> Path | None:
    """Match <stem>.<ext>.xmp strictly to <stem>.<ext> (NFC exact first, else casefold)."""
    key = normalize_nfc_casefold(media_name)
    candidates = [p for p in exact_xmp_pool.get(key, []) if p not in consumed_xmps]
    if not candidates:
        return None
    nfc_media = normalize_nfc(media_name)
    for cand in candidates:
        if normalize_nfc(cand.stem) == nfc_media:
            consumed_xmps.add(cand)
            return cand
    chosen = candidates[0]
    consumed_xmps.add(chosen)
    return chosen


def _relative_inbox_folder(fp: Path, inbox_dir: Path) -> str:
    rel_parent = fp.parent.resolve(strict=False).relative_to(inbox_dir.resolve(strict=False))
    as_posix = normalize_nfc(rel_parent.as_posix())
    return "." if as_posix == "." else as_posix


def run_stage1_hygiene(
    config: RuntimeConfig,
    guardrails: GuardrailsPolicy,
    exiftool: ExifToolBatchAdapter,
    allocator: StagingDestinationAllocator,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> Stage1Result:
    """Execute Stage 1 across _inbox/: OS junk, 4 KB magic bytes, ExifTool, and XMP binding."""
    inbox = config.inbox_dir
    cleanup_actions: list[CleanupAction] = []
    review_actions: list[PlannedAction] = []
    warnings: list[PlanWarning] = []
    candidates: list[PipelineCandidate] = []

    raw_files: list[Path] = []
    if inbox.is_symlink():
        raise PolicyError(f"Inbox root must not be a symlink: {inbox}")
    if inbox.exists():
        for root, dirs, files in os.walk(inbox, followlinks=False):
            root_p = Path(root)
            if root_p != inbox and root_p.is_symlink():
                dirs.clear()
                continue
            dirs.sort()
            safe_dirs: list[str] = []
            for d in dirs:
                dp = root_p / d
                if dp.is_symlink():
                    warnings.append(
                        PlanWarning(
                            code="symlink_or_special_skipped",
                            message="Skipped symlinked directory in _inbox/.",
                            path=str(dp),
                        )
                    )
                else:
                    safe_dirs.append(d)
            dirs[:] = safe_dirs
            files.sort()
            for name in files:
                fp = root_p / name
                try:
                    lst = fp.lstat()
                except OSError:
                    warnings.append(
                        PlanWarning(
                            code="unreadable_inbox_entry",
                            message="Skipped unreadable directory entry.",
                            path=str(fp),
                        )
                    )
                    continue
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                    warnings.append(
                        PlanWarning(
                            code="symlink_or_special_skipped",
                            message="Skipped symlink or non-regular file in _inbox/.",
                            path=str(fp),
                        )
                    )
                    continue
                guardrails.assert_within_sandbox(fp, inbox)
                if is_os_junk(name):
                    cleanup_actions.append(CleanupAction(path=str(fp)))
                elif name.lower().endswith(".partial"):
                    # DEC-044: never touch non-agent *.partial files
                    warnings.append(
                        PlanWarning(
                            code="user_partial_preserved",
                            message="Preserved non-agent .partial file untouched in _inbox/.",
                            path=str(fp),
                        )
                    )
                else:
                    raw_files.append(fp)

    by_dir_valid_xmps: dict[Path, list[Path]] = defaultdict(list)
    by_dir_exact_xmps: dict[Path, dict[str, list[Path]]] = defaultdict(lambda: defaultdict(list))
    bad_media_by_dir: dict[Path, list[tuple[Path, ReviewBucket, str]]] = defaultdict(list)
    magic_ok_media: list[tuple[Path, MediaType]] = []

    total = len(raw_files)
    for idx, fp in enumerate(raw_files, start=1):
        if on_progress is not None:
            on_progress(
                ProgressEvent(
                    stage="stage1_hygiene",
                    processed_count=idx,
                    total_count=total,
                    current_item=str(fp),
                    message=f"Inspecting Stage 1 magic bytes: {fp.name}",
                )
            )
        magic = inspect_magic_bytes(fp)
        dir_key = fp.parent.resolve(strict=False)
        if magic.kind == "xmp":
            if magic.status == "ok":
                by_dir_valid_xmps[dir_key].append(fp)
                by_dir_exact_xmps[dir_key][normalize_nfc_casefold(fp.stem)].append(fp)
            else:
                sha = AtomicFS.sha256_file(fp)
                st = fp.lstat()
                bucket: ReviewBucket = "corrupted" if magic.status == "corrupted" else "unsupported"
                dst, _ = allocator.allocate_staging_pair(
                    config.review_bucket_dir(bucket), fp.name, sha
                )
                review_actions.append(
                    PlannedAction(
                        item_id=str(uuid.uuid4()),
                        item_type="STANDALONE_XMP",
                        source_path=str(fp),
                        current_path=str(fp),
                        target_path=str(dst),
                        planned_action="QUARANTINE",
                        review_bucket=bucket,
                        original_sha256=sha,
                        file_size=st.st_size,
                        reason=magic.reason,
                    )
                )
        elif magic.status == "ok" and magic.kind in {"photo", "video"}:
            magic_ok_media.append((fp, magic.kind))
        else:
            bucket = "corrupted" if magic.status == "corrupted" else "unsupported"
            bad_media_by_dir[dir_key].append((fp, bucket, magic.reason))

    # Authoritative ExifTool check on surviving magic-bytes media
    surviving_media: list[tuple[Path, MediaType, dict[str, object]]] = []
    if magic_ok_media:
        tags_map, err_map = exiftool.read_tags_batch([fp for fp, _ in magic_ok_media])
        for fp, mtype in magic_ok_media:
            dir_key = fp.parent.resolve(strict=False)
            if fp in err_map:
                bad_media_by_dir[dir_key].append((fp, "corrupted", str(err_map[fp])))
            elif not verify_exiftool_container_match(fp.suffix.lower(), tags_map[fp]):
                bad_media_by_dir[dir_key].append(
                    (fp, "unsupported", "exiftool_container_extension_mismatch")
                )
            else:
                surviving_media.append((fp, mtype, dict(tags_map[fp])))

    consumed_xmps: set[Path] = set()

    # Step A: Quarantine corrupted/unsupported media (+ exact <stem>.<ext>.xmp FIRST per §5.1)
    for dir_key in sorted(bad_media_by_dir):
        exact_pool = by_dir_exact_xmps[dir_key]
        for fp, bucket, reason in sorted(bad_media_by_dir[dir_key], key=lambda item: str(item[0])):
            sha = AtomicFS.sha256_file(fp)
            st = fp.lstat()
            xmp_path = _pick_exact_sidecar(fp.name, exact_pool, consumed_xmps)
            xmp_sha = AtomicFS.sha256_file(xmp_path) if xmp_path is not None else None
            media_dst, xmp_dst = allocator.allocate_staging_pair(
                config.review_bucket_dir(bucket), fp.name, sha, xmp_sha
            )
            review_actions.append(
                PlannedAction(
                    item_id=str(uuid.uuid4()),
                    item_type="MEDIA",
                    source_path=str(fp),
                    current_path=str(fp),
                    target_path=str(media_dst),
                    xmp_source_path=str(xmp_path) if xmp_path else None,
                    xmp_target_path=str(xmp_dst) if xmp_dst else None,
                    planned_action="QUARANTINE",
                    review_bucket=bucket,
                    original_sha256=sha,
                    original_xmp_sha256=xmp_sha,
                    file_size=st.st_size,
                    media_type="video" if fp.suffix.lower() in VIDEO_EXTS else "photo",
                    format_ext=fp.suffix.lower(),
                    reason=reason,
                )
            )

    # Step B: Build surviving candidates and bind <stem>.<ext>.xmp exact sidecars
    by_dir_candidates: dict[Path, list[PipelineCandidate]] = defaultdict(list)
    for fp, mtype, tags in surviving_media:
        sha = AtomicFS.sha256_file(fp)
        st = fp.lstat()
        dir_key = fp.parent.resolve(strict=False)
        exact_xmp = _pick_exact_sidecar(fp.name, by_dir_exact_xmps[dir_key], consumed_xmps)
        xmp_sha = AtomicFS.sha256_file(exact_xmp) if exact_xmp is not None else None
        cand = PipelineCandidate(
            item_id=str(uuid.uuid4()),
            scope="inbox",
            source_path=fp,
            current_path=fp,
            original_inbox_folder=_relative_inbox_folder(fp, inbox),
            file_size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            media_type=mtype,
            format_ext=fp.suffix.lower(),
            original_sha256=sha,
            xmp_source_path=exact_xmp,
            xmp_sha256=xmp_sha,
        )
        cand.populate_exif_fields(tags)
        candidates.append(cand)
        by_dir_candidates[dir_key].append(cand)

    # Step C: Resolve fallback <stem>.xmp across surviving valid media in same directory
    for dir_key in sorted(by_dir_valid_xmps):
        dir_cands = by_dir_candidates.get(dir_key, [])
        by_stem: dict[str, list[PipelineCandidate]] = defaultdict(list)
        for cand in dir_cands:
            by_stem[normalize_nfc_casefold(cand.current_path.stem)].append(cand)

        for xmp_path in sorted(by_dir_valid_xmps[dir_key]):
            if xmp_path in consumed_xmps:
                continue
            stem_key = normalize_nfc_casefold(xmp_path.stem)
            matching = by_stem.get(stem_key, [])
            target_cand = _resolve_fallback_xmp_target(matching)
            if target_cand is not None:
                consumed_xmps.add(xmp_path)
                target_cand.xmp_source_path = xmp_path
                target_cand.xmp_sha256 = AtomicFS.sha256_file(xmp_path)
            else:
                consumed_xmps.add(xmp_path)
                xmp_sha = AtomicFS.sha256_file(xmp_path)
                st = xmp_path.lstat()
                dst, _ = allocator.allocate_staging_pair(
                    config.review_bucket_dir("unsupported"), xmp_path.name, xmp_sha
                )
                reason = "ambiguous_or_redundant_xmp" if matching else "unattached_standalone_xmp"
                review_actions.append(
                    PlannedAction(
                        item_id=str(uuid.uuid4()),
                        item_type="STANDALONE_XMP",
                        source_path=str(xmp_path),
                        current_path=str(xmp_path),
                        target_path=str(dst),
                        planned_action="QUARANTINE",
                        review_bucket="unsupported",
                        original_sha256=xmp_sha,
                        file_size=st.st_size,
                        reason=reason,
                    )
                )

    # Batch-read XMP metadata cleanly for all surviving bound sidecars
    bound_xmps = sorted({cand.xmp_source_path for cand in candidates if cand.xmp_source_path})
    if bound_xmps:
        xmp_tags_map, xmp_err_map = exiftool.read_tags_batch(bound_xmps)
        for cand in candidates:
            if cand.xmp_source_path is None:
                continue
            if cand.xmp_source_path in xmp_err_map:
                # Rare corrupt bound XMP detected by ExifTool -> quarantine candidate + bound XMP
                cand.quarantine_bucket = "corrupted"
                cand.quarantine_reason = f"corrupt_bound_xmp: {xmp_err_map[cand.xmp_source_path]}"
            elif cand.xmp_source_path in xmp_tags_map:
                cand.xmp_tags = dict(xmp_tags_map[cand.xmp_source_path])

    surviving_after_xmp: list[PipelineCandidate] = []
    for cand in candidates:
        if cand.quarantine_bucket == "corrupted":
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand, "corrupted", cand.quarantine_reason
                )
            )
        else:
            surviving_after_xmp.append(cand)

    return Stage1Result(
        candidates=surviving_after_xmp,
        review_actions=review_actions,
        cleanup_actions=cleanup_actions,
        warnings=warnings,
    )


def _resolve_fallback_xmp_target(
    matching: list[PipelineCandidate],
) -> PipelineCandidate | None:
    """Resolve <stem>.xmp target among surviving valid media per domain_rules §5.1."""
    if not matching:
        return None
    raws = [c for c in matching if c.format_ext in RAW_EXTS]
    if raws:
        if len(raws) == 1 and raws[0].xmp_source_path is None:
            return raws[0]
        return None

    stills = [
        c
        for c in matching
        if c.format_ext in PHOTO_SELF_CONTAINED_EXTS
        and c.format_ext in {".jpg", ".jpeg", ".heic", ".heif"}
    ]
    movs = [c for c in matching if c.format_ext == ".mov"]
    if stills and movs and len(matching) == len(stills) + len(movs):
        if len(stills) == 1 and stills[0].xmp_source_path is None:
            return stills[0]
        return None

    if len(matching) == 1 and matching[0].xmp_source_path is None:
        return matching[0]
    return None
