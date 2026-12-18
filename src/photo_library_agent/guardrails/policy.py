"""Unified GuardrailsPolicy (PathSandbox, flock, StalenessGuard, PolicyError)."""

from __future__ import annotations

import fcntl
import os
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
    LockBusyError,
    PlanStaleError,
    PolicyError,
    VolumeIOError,
)

__all__ = [
    "ConflictAbortError",
    "GuardrailsPolicy",
    "LockBusyError",
    "PlanStaleError",
    "PolicyError",
    "VolumeIOError",
]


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
            for forbidden_sub in ("_inbox", "_needs_date", "_review"):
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
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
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
        for root, dirs, files in os.walk(inbox):
            dirs.sort()
            files.sort()
            root_path = Path(root)
            for name in files:
                if is_os_junk(name):
                    continue
                fp = root_path / name
                self.assert_within_sandbox(fp, inbox)
                st = fp.stat()
                snapshots.append(
                    ScopedFileSnapshot(
                        path=str(fp),
                        normalized_key=normalize_nfc_casefold(str(fp)),
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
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
        seen_keys: set[str] = set()

        if mode == "INBOX":
            for snap in self._walk_inbox_files():
                if snap.normalized_key not in seen_keys:
                    seen_keys.add(snap.normalized_key)
                    snapshots.append(snap)

        needs_dir = self.config.needs_date_dir
        for nd_path in sorted(needs_date_paths, key=lambda p: str(p)):
            if not nd_path.exists() or not nd_path.is_file():
                continue
            self.assert_within_sandbox(nd_path, needs_dir)
            st = nd_path.stat()
            norm_key = normalize_nfc_casefold(str(nd_path))
            if norm_key not in seen_keys:
                seen_keys.add(norm_key)
                snapshots.append(
                    ScopedFileSnapshot(
                        path=str(nd_path),
                        normalized_key=norm_key,
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        scope_root="needs_date",
                    )
                )

        snapshots.sort(key=lambda item: item.normalized_key)
        return snapshots

    def verify_and_lock_plan(
        self,
        db: LibraryDB,
        plan_token: str,
        now: datetime | None = None,
    ) -> DryRunPlan:
        """Verify TTL, index_version, source_scope, destination non-existence; lock EXECUTING."""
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

        self._verify_source_scope(db, plan)
        self._verify_targets_absent(db, plan)

        if not db.transition_plan_status(plan_token, "PENDING", "EXECUTING"):
            raise PlanStaleError(f"Failed to lock DryRunPlan {plan_token} for execution.")
        return plan

    def _verify_source_scope(self, db: LibraryDB, plan: DryRunPlan) -> None:
        expected_map = {
            snap.normalized_key: (snap.size, snap.mtime_ns) for snap in plan.source_scope
        }

        actual_map: dict[str, tuple[int, int]] = {}
        if plan.mode == "INBOX":
            for snap in self._walk_inbox_files():
                actual_map[snap.normalized_key] = (snap.size, snap.mtime_ns)

        needs_dir = self.config.needs_date_dir
        for snap in plan.source_scope:
            if snap.scope_root == "needs_date":
                p = Path(snap.path)
                if not p.is_file():
                    db.transition_plan_status(plan.plan_token, "PENDING", "ABORTED")
                    raise PlanStaleError(
                        f"Scoped _needs_date file missing prior to execution: {snap.path}"
                    )
                self.assert_within_sandbox(p, needs_dir)
                st = p.stat()
                actual_map[snap.normalized_key] = (st.st_size, st.st_mtime_ns)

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
