"""Bounded subprocess runner preventing unbounded stdout/stderr buffering on untrusted media."""

from __future__ import annotations

import errno
import subprocess
import threading
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass

from photo_library_agent.errors import VolumeIOError

MAX_STDERR_BYTES = 1024 * 1024  # 1 MiB stderr cap

VOLUME_IO_ERRNOS = frozenset(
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


@dataclass(frozen=True, slots=True)
class BoundedProcessResult:
    """Result from a bounded subprocess execution."""

    returncode: int
    stdout: bytes
    stderr: bytes


class BoundedSubprocessTimeoutError(TimeoutError):
    """Raised when a bounded subprocess exceeds timeout_sec."""


class BoundedSubprocessOutputLimitError(RuntimeError):
    """Raised when stdout or stderr exceeds configured byte limit."""

    def __init__(self, stream_name: str, limit_bytes: int) -> None:
        super().__init__(f"Subprocess {stream_name} exceeded {limit_bytes} byte limit.")
        self.stream_name = stream_name
        self.limit_bytes = limit_bytes


def _read_stream_capped(
    stream: object,
    *,
    stream_name: str,
    limit_bytes: int,
    proc: subprocess.Popen[bytes],
    chunks: list[bytes],
    overflow: list[tuple[str, int]],
    lock: threading.Lock,
) -> None:
    read_fn = getattr(stream, "read", None)
    if read_fn is None:
        return
    total = 0
    while True:
        chunk = read_fn(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > limit_bytes:
            with lock:
                if not overflow:
                    overflow.append((stream_name, limit_bytes))
            with suppress(OSError):
                proc.kill()
            break
        chunks.append(chunk)


def run_bounded_subprocess(
    cmd: Sequence[str],
    *,
    timeout_sec: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int = MAX_STDERR_BYTES,
) -> BoundedProcessResult:
    """Execute cmd with shell=False, explicit timeout, and live stdout/stderr byte caps."""
    try:
        proc = subprocess.Popen(
            list(cmd),
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        if exc.errno in VOLUME_IO_ERRNOS:
            raise VolumeIOError(f"Volume I/O error spawning {cmd[0]}: {exc}") from exc
        raise

    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    overflow: list[tuple[str, int]] = []
    lock = threading.Lock()

    t_out = threading.Thread(
        target=_read_stream_capped,
        args=(proc.stdout,),
        kwargs={
            "stream_name": "stdout",
            "limit_bytes": max_stdout_bytes,
            "proc": proc,
            "chunks": out_chunks,
            "overflow": overflow,
            "lock": lock,
        },
        daemon=True,
    )
    t_err = threading.Thread(
        target=_read_stream_capped,
        args=(proc.stderr,),
        kwargs={
            "stream_name": "stderr",
            "limit_bytes": max_stderr_bytes,
            "proc": proc,
            "chunks": err_chunks,
            "overflow": overflow,
            "lock": lock,
        },
        daemon=True,
    )
    t_out.start()
    t_err.start()

    try:
        proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        with suppress(OSError):
            proc.kill()
        with suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=2.0)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        raise BoundedSubprocessTimeoutError(
            f"Command {cmd[0]} timed out after {timeout_sec}s"
        ) from exc
    finally:
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if proc.stdout is not None:
            with suppress(OSError):
                proc.stdout.close()
        if proc.stderr is not None:
            with suppress(OSError):
                proc.stderr.close()

    if overflow:
        stream_name, limit_bytes = overflow[0]
        raise BoundedSubprocessOutputLimitError(stream_name, limit_bytes)

    return BoundedProcessResult(
        returncode=int(proc.returncode),
        stdout=b"".join(out_chunks),
        stderr=b"".join(err_chunks),
    )
