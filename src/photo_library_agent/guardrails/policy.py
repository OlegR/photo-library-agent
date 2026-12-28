"""Unified GuardrailsPolicy (PathSandbox, flock, StalenessGuard, PolicyError)."""

from __future__ import annotations

import errno
import fcntl
import math
import os
import stat
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from photo_library_agent.config import RuntimeConfig, validate_loopback_http_url
from photo_library_agent.contracts import (
    DryRunPlan,
    PlanMode,
    PreferenceKey,
    PreferenceRecord,
    PreferenceSnapshot,
    ScopedFileSnapshot,
    is_os_junk,
    normalize_nfc_casefold,
)
from photo_library_agent.db.store import LibraryDB
from photo_library_agent.errors import (
    ConflictAbortError,
    ExternalToolError,
    LockBusyError,
    PlanStaleError,
    PolicyError,
    VolumeIOError,
)

__all__ = [
    "CLAMP_BOUNDS",
    "DEFAULT_PREFERENCES",
    "ConflictAbortError",
    "ExternalToolError",
    "GuardrailsPolicy",
    "LockBusyError",
    "PlanStaleError",
    "PolicyError",
    "VolumeIOError",
]

DEFAULT_PREFERENCES: dict[PreferenceKey, float] = {
    "blur_laplacian_threshold": 100.0,
    "exposure_clip_ratio": 0.85,
    "variant_similarity_threshold": 0.90,
    "burst_similarity_threshold": 0.92,
}

CLAMP_BOUNDS: dict[PreferenceKey, tuple[float, float]] = {
    "blur_laplacian_threshold": (30.0, 250.0),
    "exposure_clip_ratio": (0.70, 0.95),
    "variant_similarity_threshold": (0.80, 0.96),
    "burst_similarity_threshold": (0.82, 0.97),
}

_LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})

_VOLUME_IO_ERRNOS = frozenset(
    {
        errno.ENOSPC,
        errno.EIO,
        errno.EROFS,
        errno.EACCES,
        errno.EPERM,
        errno.EDQUOT,
        errno.ENXIO,
    }
)


class GuardrailsPolicy:
    """Enforces workspace separation, single-writer lock, sandbox checks, and plan staleness."""

    def __init__(self, config: RuntimeConfig) -> None:
        self.config = config
        self.validate_roots_non_overlap(
            archive_root=config.archive_root,
            staging_root=config.staging_root,
            data_dir=config.data_dir,
        )

    @staticmethod
    def validate_roots_non_overlap(
        archive_root: Path,
        staging_root: Path,
        data_dir: Path,
    ) -> None:
        """Enforce Mutual Non-Overlap Invariant across logical, resolved & symlink-free roots."""
        for label, root in (
            ("archive_root", archive_root),
            ("staging_root", staging_root),
            ("data_dir", data_dir),
        ):
            if root.is_symlink():
                raise PolicyError(f"{label} must not be a symlink: {root}")
            if root.exists() and not root.is_dir():
                raise PolicyError(f"{label} must be a directory, not a file: {root}")
        for forbidden_sub in ("_inbox", "_needs_date", "_review", ".tmp_staging"):
            sub_abs = Path(os.path.abspath(staging_root)) / forbidden_sub
            if sub_abs.is_symlink():
                raise PolicyError(f"Staging workspace directory must not be a symlink: {sub_abs}")

        variants = (
            (
                Path(os.path.abspath(archive_root)),
                Path(os.path.abspath(staging_root)),
                Path(os.path.abspath(data_dir)),
            ),
            (
                archive_root.resolve(strict=False),
                staging_root.resolve(strict=False),
                data_dir.resolve(strict=False),
            ),
        )
        for arc, stg, dat in variants:
            if arc == stg or stg.is_relative_to(arc) or arc.is_relative_to(stg):
                raise PolicyError(
                    f"archive_root ({arc}) and staging_root ({stg}) must not overlap or nest."
                )
            if dat == arc or dat.is_relative_to(arc):
                raise PolicyError(
                    f"data_dir ({dat}) must reside strictly outside archive_root ({arc})."
                )
            if dat == stg:
                raise PolicyError(f"data_dir ({dat}) must not equal staging_root ({stg}).")
            for forbidden_sub in ("_inbox", "_needs_date", "_review", ".tmp_staging"):
                sub_dir = stg / forbidden_sub
                if dat == sub_dir or dat.is_relative_to(sub_dir):
                    raise PolicyError(
                        f"data_dir ({dat}) must not reside inside staging folder ({sub_dir})."
                    )

    @staticmethod
    def assert_within_sandbox(
        path: Path, allowed_root: Path, *, strict_child: bool = False
    ) -> Path:
        """Verify resolved path sits within allowed_root (protects against traversal/symlinks)."""
        resolved_root = allowed_root.resolve(strict=False)
        resolved_path = path.resolve(strict=False)
        if not resolved_path.is_relative_to(resolved_root):
            raise PolicyError(f"Path {resolved_path} escapes allowed sandbox root {resolved_root}.")
        if strict_child and resolved_path == resolved_root:
            raise PolicyError(
                f"File path {resolved_path} must be inside root directory {resolved_root}."
            )
        return resolved_path

    @staticmethod
    def validate_preference_key(key: str) -> PreferenceKey:
        """Ensure key is a recognized M1.2 preference threshold key."""
        for valid_key in CLAMP_BOUNDS:
            if key == valid_key:
                return valid_key
        supported = ", ".join(sorted(CLAMP_BOUNDS))
        raise PolicyError(f"Unknown preference key {key!r}; expected one of: {supported}.")

    @staticmethod
    def clamp_preference_value(key: PreferenceKey, value: float) -> float:
        """Clamp persisted threshold value safely inside CLAMP_BOUNDS."""
        lo, hi = CLAMP_BOUNDS[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return DEFAULT_PREFERENCES[key]
        fval = float(value)
        if not math.isfinite(fval):
            return DEFAULT_PREFERENCES[key]
        return float(min(hi, max(lo, fval)))

    @classmethod
    def validate_preference_write(cls, key: str, value: float) -> tuple[PreferenceKey, float]:
        """Fail fast with PolicyError if key is invalid or proposed value exits CLAMP_BOUNDS."""
        typed_key = cls.validate_preference_key(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PolicyError(f"Preference {typed_key} requires a finite numeric value.")
        fval = float(value)
        if not math.isfinite(fval):
            raise PolicyError(f"Preference {typed_key} cannot be NaN or infinite.")
        lo, hi = CLAMP_BOUNDS[typed_key]
        if fval < lo or fval > hi:
            raise PolicyError(
                f"Preference {typed_key}={fval} outside safe Guardrails bounds [{lo}, {hi}]."
            )
        return typed_key, fval

    @classmethod
    def resolve_preference_snapshot(cls, rows: Iterable[PreferenceRecord]) -> PreferenceSnapshot:
        """Merge SQLite overrides onto defaults with defensive clamping against DB tampering."""
        resolved: dict[PreferenceKey, float] = dict(DEFAULT_PREFERENCES)
        clamped_records: list[PreferenceRecord] = []
        for rec in rows:
            if rec.key not in CLAMP_BOUNDS:
                continue
            clamped = cls.clamp_preference_value(rec.key, rec.value)
            resolved[rec.key] = clamped
            clamped_records.append(
                PreferenceRecord(
                    key=rec.key,
                    value=clamped,
                    updated_at=rec.updated_at,
                    updated_by=rec.updated_by,
                )
            )
        return PreferenceSnapshot(
            blur_laplacian_threshold=resolved["blur_laplacian_threshold"],
            exposure_clip_ratio=resolved["exposure_clip_ratio"],
            variant_similarity_threshold=resolved["variant_similarity_threshold"],
            burst_similarity_threshold=resolved["burst_similarity_threshold"],
            records=clamped_records,
        )

    @staticmethod
    def validate_loopback_vlm_url(raw_url: str) -> str:
        """Enforce unconditional loopback-only Ollama HTTP endpoint (ADR-005 / DEC-036)."""
        return validate_loopback_http_url(raw_url)

    @contextmanager
    def acquire_flock(self) -> Iterator[None]:
        """Acquire exclusive non-blocking flock on <STAGING_ROOT>/.agent.lock."""
        lock_path = self.config.lock_file
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            if exc.errno in _VOLUME_IO_ERRNOS:
                raise VolumeIOError(f"Cannot open lock file {lock_path}: {exc}") from exc
            if exc.errno == errno.ELOOP:
                raise PolicyError(f"Lock file must not be a symlink: {lock_path}") from exc
            raise
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LockBusyError(f"Another photo-agent process holds lock: {lock_path}") from exc
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _walk_inbox_files(self) -> list[ScopedFileSnapshot]:
        snapshots: list[ScopedFileSnapshot] = []
        inbox = self.config.inbox_dir
        if inbox.is_symlink():
            raise PolicyError(f"_inbox directory must not be a symlink: {inbox}")
        if not inbox.exists():
            return snapshots
        for root, dirs, files in os.walk(inbox, followlinks=False):
            dirs.sort()
            files.sort()
            root_path = Path(root)
            for name in files:
                if is_os_junk(name):
                    continue
                fp = root_path / name
                try:
                    lst = fp.lstat()
                except OSError:
                    continue
                # Skip symlinks & non-regular files (FIFOs, sockets) safely without dereferencing
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                    continue
                self.assert_within_sandbox(fp, inbox)
                snapshots.append(
                    ScopedFileSnapshot(
                        path=str(fp),
                        normalized_key=normalize_nfc_casefold(str(fp)),
                        size=lst.st_size,
                        mtime_ns=lst.st_mtime_ns,
                        scope_root="inbox",
                    )
                )
        return snapshots

    def scan_scope_snapshot(
        self,
        mode: PlanMode,
        needs_date_paths: Iterable[Path] = (),
    ) -> list[ScopedFileSnapshot]:
        """Capture exact (path, normalized_key, size, mtime_ns) snapshot for StalenessGuard."""
        snapshots: list[ScopedFileSnapshot] = []
        seen_paths: set[str] = set()

        if mode == "INBOX":
            for snap in self._walk_inbox_files():
                if snap.path not in seen_paths:
                    seen_paths.add(snap.path)
                    snapshots.append(snap)

        needs_dir = self.config.needs_date_dir
        for nd_path in sorted(needs_date_paths, key=lambda p: str(p)):
            self.assert_within_sandbox(nd_path, needs_dir)
            try:
                lst = nd_path.lstat()
            except OSError as exc:
                raise PolicyError(f"Selected _needs_date file missing: {nd_path}") from exc
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                raise PolicyError(f"Selected _needs_date path is not a regular file: {nd_path}")
            nd_str = str(nd_path)
            if nd_str not in seen_paths:
                seen_paths.add(nd_str)
                snapshots.append(
                    ScopedFileSnapshot(
                        path=nd_str,
                        normalized_key=normalize_nfc_casefold(nd_str),
                        size=lst.st_size,
                        mtime_ns=lst.st_mtime_ns,
                        scope_root="needs_date",
                    )
                )

        snapshots.sort(key=lambda item: (item.normalized_key, item.path))
        return snapshots

    def verify_and_lock_plan(
        self,
        db: LibraryDB,
        plan_token: str,
        now: datetime | None = None,
    ) -> DryRunPlan:
        """Verify TTL, index_version, sandbox paths, source_scope, targets; lock EXECUTING."""
        current_time = now or datetime.now(UTC)
        record = db.get_dry_run_plan(plan_token)
        if record is None:
            raise PlanStaleError(f"Unknown DryRunPlan token: {plan_token}")
        if record.status != "PENDING":
            raise PlanStaleError(
                f"DryRunPlan {plan_token} is not PENDING (status={record.status})."
            )

        plan = DryRunPlan.model_validate_json(record.plan_payload_json)
        if (
            plan.plan_token != record.plan_token
            or plan.mode != record.mode
            or plan.index_version != record.index_version
        ):
            db.transition_plan_status(plan_token, "PENDING", "ABORTED")
            raise PolicyError(
                f"Tampered DryRunPlan payload headers detected for token {plan_token}."
            )
        expires_at = plan.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if current_time > expires_at:
            db.transition_plan_status(plan_token, "PENDING", "EXPIRED")
            raise PlanStaleError(f"DryRunPlan {plan_token} expired at {expires_at.isoformat()}.")

        meta = db.get_index_metadata()
        if meta.index_version != plan.index_version:
            db.transition_plan_status(plan_token, "PENDING", "ABORTED")
            raise PlanStaleError(
                f"Archive index_version drifted ({plan.index_version} -> {meta.index_version})."
            )

        self._verify_plan_sandbox_paths(db, plan)
        self._verify_source_scope(db, plan)
        self._verify_targets_absent(db, plan)

        if not db.transition_plan_status(plan_token, "PENDING", "EXECUTING"):
            raise PlanStaleError(f"Failed to lock DryRunPlan {plan_token} for execution.")
        return plan

    def _verify_plan_sandbox_paths(self, db: LibraryDB, plan: DryRunPlan) -> None:
        archive_root = self.config.resolved_archive_root
        inbox_dir = self.config.inbox_dir
        needs_dir = self.config.needs_date_dir
        review_dir = self.config.review_dir

        try:
            for action in plan.all_actions:
                uuid.UUID(action.item_id)
                self.assert_within_sandbox(Path(action.source_path), inbox_dir, strict_child=True)
                cur_p = Path(action.current_path)
                if plan.mode == "NEEDS_DATE_REENTRY":
                    self.assert_within_sandbox(cur_p, needs_dir, strict_child=True)
                else:
                    try:
                        self.assert_within_sandbox(cur_p, inbox_dir, strict_child=True)
                    except PolicyError:
                        self.assert_within_sandbox(cur_p, needs_dir, strict_child=True)
                if action.xmp_source_path is not None:
                    xmp_s = Path(action.xmp_source_path)
                    if plan.mode == "NEEDS_DATE_REENTRY":
                        self.assert_within_sandbox(xmp_s, needs_dir, strict_child=True)
                    else:
                        try:
                            self.assert_within_sandbox(xmp_s, inbox_dir, strict_child=True)
                        except PolicyError:
                            self.assert_within_sandbox(xmp_s, needs_dir, strict_child=True)

                target_p = Path(action.target_path)
                if action.planned_action == "ARCHIVE":
                    self.assert_within_sandbox(target_p, archive_root, strict_child=True)
                elif action.planned_action == "NEEDS_DATE":
                    self.assert_within_sandbox(target_p, needs_dir, strict_child=True)
                else:
                    self.assert_within_sandbox(target_p, review_dir, strict_child=True)

                if action.xmp_target_path is not None:
                    xmp_t = Path(action.xmp_target_path)
                    if action.planned_action == "ARCHIVE":
                        try:
                            self.assert_within_sandbox(xmp_t, archive_root, strict_child=True)
                        except PolicyError:
                            self.assert_within_sandbox(xmp_t, review_dir, strict_child=True)
                    elif action.planned_action == "NEEDS_DATE":
                        self.assert_within_sandbox(xmp_t, needs_dir, strict_child=True)
                    else:
                        self.assert_within_sandbox(xmp_t, review_dir, strict_child=True)

            for cleanup in plan.cleanup_actions:
                if cleanup.kind != "os_junk" or not is_os_junk(Path(cleanup.path).name):
                    raise PolicyError(f"Unauthorized cleanup action in plan: {cleanup.path}")
                self.assert_within_sandbox(Path(cleanup.path), inbox_dir, strict_child=True)
        except (ValueError, PolicyError) as exc:
            db.transition_plan_status(plan.plan_token, "PENDING", "ABORTED")
            raise PolicyError(f"Invalid DryRunPlan sandbox/UUID payload: {exc}") from exc

    def _verify_source_scope(self, db: LibraryDB, plan: DryRunPlan) -> None:
        expected_map = {snap.path: (snap.size, snap.mtime_ns) for snap in plan.source_scope}

        for action in plan.all_actions:
            if action.current_path not in expected_map:
                db.transition_plan_status(plan.plan_token, "PENDING", "ABORTED")
                raise PolicyError(
                    f"Action current_path missing from source_scope: {action.current_path}"
                )
            if action.xmp_source_path is not None and action.xmp_source_path not in expected_map:
                db.transition_plan_status(plan.plan_token, "PENDING", "ABORTED")
                raise PolicyError(
                    f"Action xmp_source_path missing from source_scope: {action.xmp_source_path}"
                )

        actual_map: dict[str, tuple[int, int]] = {}
        if plan.mode == "INBOX":
            for snap in self._walk_inbox_files():
                actual_map[snap.path] = (snap.size, snap.mtime_ns)

        needs_dir = self.config.needs_date_dir
        for snap in plan.source_scope:
            if snap.scope_root == "needs_date":
                p = Path(snap.path)
                self.assert_within_sandbox(p, needs_dir)
                try:
                    lst = p.lstat()
                except OSError as exc:
                    db.transition_plan_status(plan.plan_token, "PENDING", "ABORTED")
                    raise PlanStaleError(
                        f"Scoped _needs_date file missing prior to execution: {snap.path}"
                    ) from exc
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                    db.transition_plan_status(plan.plan_token, "PENDING", "ABORTED")
                    raise PlanStaleError(
                        f"Scoped _needs_date path is not a regular file: {snap.path}"
                    )
                actual_map[snap.path] = (lst.st_size, lst.st_mtime_ns)

        if actual_map != expected_map:
            db.transition_plan_status(plan.plan_token, "PENDING", "ABORTED")
            raise PlanStaleError(
                f"Workspace source_scope drifted for DryRunPlan {plan.plan_token}; "
                "re-planning required."
            )

    def _verify_targets_absent(self, db: LibraryDB, plan: DryRunPlan) -> None:
        for action in plan.all_actions:
            for target_str in (action.target_path, action.xmp_target_path):
                if target_str is None:
                    continue
                target_path = Path(target_str)
                if target_path.exists() or target_path.is_symlink():
                    db.transition_plan_status(plan.plan_token, "PENDING", "ABORTED")
                    raise PlanStaleError(
                        f"Planned destination already exists (DEC-037): {target_path}"
                    )
