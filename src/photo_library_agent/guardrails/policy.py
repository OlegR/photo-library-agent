"""Unified GuardrailsPolicy (PathSandbox, flock, StalenessGuard, PolicyError)."""

from __future__ import annotations

import errno
import fcntl
import os
import stat
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    DryRunPlan,
    PlanMode,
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
    "ConflictAbortError",
    "ExternalToolError",
    "GuardrailsPolicy",
    "LockBusyError",
    "PlanStaleError",
    "PolicyError",
    "VolumeIOError",
]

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
        """Enforce Mutual Non-Overlap Invariant across both logical and resolved roots."""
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
    def assert_within_sandbox(path: Path, allowed_root: Path) -> Path:
        """Verify resolved path sits within allowed_root (protects against traversal/symlinks)."""
        resolved_root = allowed_root.resolve(strict=False)
        resolved_path = path.resolve(strict=False)
        if not resolved_path.is_relative_to(resolved_root):
            raise PolicyError(f"Path {resolved_path} escapes allowed sandbox root {resolved_root}.")
        return resolved_path

    @contextmanager
    def acquire_flock(self) -> Iterator[None]:
        """Acquire exclusive non-blocking flock on <STAGING_ROOT>/.agent.lock."""
        lock_path = self.config.lock_file
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            if exc.errno in _VOLUME_IO_ERRNOS:
                raise VolumeIOError(f"Cannot open lock file {lock_path}: {exc}") from exc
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
        staging_root = self.config.resolved_staging_root
        archive_root = self.config.resolved_archive_root
        inbox_dir = self.config.inbox_dir
        needs_dir = self.config.needs_date_dir
        review_dir = self.config.review_dir

        try:
            for action in plan.all_actions:
                uuid.UUID(action.item_id)
                self.assert_within_sandbox(Path(action.source_path), staging_root)
                self.assert_within_sandbox(Path(action.current_path), staging_root)
                if action.xmp_source_path is not None:
                    self.assert_within_sandbox(Path(action.xmp_source_path), staging_root)

                target_p = Path(action.target_path)
                if action.planned_action == "ARCHIVE":
                    self.assert_within_sandbox(target_p, archive_root)
                elif action.planned_action == "NEEDS_DATE":
                    self.assert_within_sandbox(target_p, needs_dir)
                else:
                    self.assert_within_sandbox(target_p, review_dir)

                if action.xmp_target_path is not None:
                    xmp_t = Path(action.xmp_target_path)
                    if not (
                        xmp_t.resolve(strict=False).is_relative_to(archive_root)
                        or xmp_t.resolve(strict=False).is_relative_to(needs_dir)
                        or xmp_t.resolve(strict=False).is_relative_to(review_dir)
                    ):
                        raise PolicyError(f"XMP target escapes allowed roots: {xmp_t}")

            for cleanup in plan.cleanup_actions:
                self.assert_within_sandbox(Path(cleanup.path), inbox_dir)
        except (ValueError, PolicyError) as exc:
            db.transition_plan_status(plan.plan_token, "PENDING", "ABORTED")
            raise PolicyError(f"Invalid DryRunPlan sandbox/UUID payload: {exc}") from exc

    def _verify_source_scope(self, db: LibraryDB, plan: DryRunPlan) -> None:
        expected_map = {snap.path: (snap.size, snap.mtime_ns) for snap in plan.source_scope}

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
