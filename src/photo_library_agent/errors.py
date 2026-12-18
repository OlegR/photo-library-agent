"""Shared domain and guardrail exception hierarchy for Photo Library Organizer Agent."""

from __future__ import annotations


class PolicyError(Exception):
    """Base policy/validation error (CLI exit code 2)."""

    exit_code: int = 2


class LockBusyError(PolicyError):
    """Raised when .agent.lock is already held by another process (CLI exit code 3)."""

    exit_code: int = 3


class PlanStaleError(PolicyError):
    """Raised when DryRunPlan expired, drifted, or collided on destination (CLI exit code 4)."""

    exit_code: int = 4


class ConflictAbortError(PolicyError):
    """Raised on DEC-037 FileExistsError or Crash-Reconcile source conflict (CLI exit code 4)."""

    exit_code: int = 4


class ExternalToolError(RuntimeError):
    """Raised when an external media tool fails or is missing (CLI exit code 4)."""

    exit_code: int = 4


class VolumeIOError(RuntimeError):
    """Raised on system/volume I/O failures such as ENOSPC/EIO/EROFS/EACCES (CLI exit code 5)."""

    exit_code: int = 5
