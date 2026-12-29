"""Single persistent ExifTool (-stay_open True) adapter with safety & error classification."""

from __future__ import annotations

import base64
import contextlib
import itertools
import json
import os
import queue
import re
import secrets
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from photo_library_agent.errors import ExternalToolError, VolumeIOError
from photo_library_agent.tools._proc import (
    VOLUME_IO_ERRNOS,
    BoundedSubprocessOutputLimitError,
    BoundedSubprocessTimeoutError,
    run_bounded_subprocess,
)
from photo_library_agent.tools.magic_bytes import RAW_EXTS, VIDEO_LEGACY_EXTS


class ExifToolSystemIOError(VolumeIOError):
    """System or volume I/O error reported by ExifTool (triggers immediate Stage 8 abort)."""


class ExifToolUnsupportedTagError(RuntimeError):
    """Unsupported write tag/container (triggers DEC-030 .xmp fallback on .png/.3gp)."""


class ExifToolCorruptedFileError(ExternalToolError):
    """Per-file corruption or unreadable container (isolates item to _review/corrupted/)."""


class ExifToolDisallowedMutationError(ValueError):
    """Raised if caller attempts direct ExifTool write on RAW or .avi/.mpg/.mpeg binary."""


_NON_MUTATED_MEDIA_EXTS = RAW_EXTS | VIDEO_LEGACY_EXTS
_VALID_TAG_KEY_RE = re.compile(r"^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?::[A-Za-z0-9_]+)?$")
MAX_EXIFTOOL_OUTPUT_BYTES = 64 * 1024 * 1024

_SYSTEM_IO_RE = re.compile(
    r"(?:no space left on device|permission denied|read-only file system|"
    r"input/output error|device not configured|operation not permitted|disk quota exceeded)",
    re.IGNORECASE,
)
_UNSUPPORTED_WRITE_RE = re.compile(
    r"(?:writing of .* is not yet supported|can't currently write|"
    r"writing of .* files is not supported)",
    re.IGNORECASE,
)
_CORRUPT_FILE_RE = re.compile(
    r"(?:file format error|jpeg format error|corrupted .* image|bad .* directory|"
    r"truncated|not a valid|unknown file type|error reading|file is empty|premature end|"
    r"corrupted|invalid .* header|file not found)",
    re.IGNORECASE,
)
_FATAL_WARNING_RE = re.compile(
    r"(?:jpeg format error|file format error|png format error|truncated|bad .* header)",
    re.IGNORECASE,
)


def classify_exiftool_error(stderr_text: str, returncode: int = 0) -> Exception | None:
    """Classify ExifTool stderr/exit code into SystemIO / Unsupported / Corrupted."""
    cleaned = stderr_text.strip()
    if not cleaned and returncode == 0:
        return None
    if _SYSTEM_IO_RE.search(cleaned):
        return ExifToolSystemIOError(cleaned or "ExifTool volume I/O error")
    if _UNSUPPORTED_WRITE_RE.search(cleaned):
        return ExifToolUnsupportedTagError(cleaned)
    if _CORRUPT_FILE_RE.search(cleaned):
        return ExifToolCorruptedFileError(cleaned)
    if returncode != 0 or "Error:" in cleaned:
        return ExifToolCorruptedFileError(cleaned or f"ExifTool failed (rc={returncode})")
    return None


def _extract_record_error(rec: Mapping[str, Any]) -> Exception | None:
    err_val = rec.get("ExifTool:Error") or rec.get("Error")
    if err_val:
        err = classify_exiftool_error(str(err_val), returncode=1)
        if isinstance(err, ExifToolSystemIOError):
            raise err
        return err or ExifToolCorruptedFileError(str(err_val))
    warn_val = rec.get("ExifTool:Warning") or rec.get("Warning")
    if warn_val and _FATAL_WARNING_RE.search(str(warn_val)):
        return ExifToolCorruptedFileError(str(warn_val))
    return None


def _canonicalize_for_execve(path: Path) -> str:
    """Canonicalize to absolute POSIX path (/..., never starting with '-' or '@')."""
    raw = os.path.abspath(os.fspath(path))
    if "\0" in raw:
        raise ExifToolCorruptedFileError("Embedded NUL byte in file path.")
    if not raw.startswith("/"):
        raise ExifToolCorruptedFileError(f"Non-absolute path rejected: {raw!r}")
    return raw


def _has_line_control_chars(value: str) -> bool:
    return "\n" in value or "\r" in value or "\0" in value


class _StreamReader:
    """Background daemon line reader to drain stdout/stderr without pipe deadlocks."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            for line in iter(self._stream.readline, ""):
                self._queue.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._queue.put(None)

    def join(self, timeout: float = 0.5) -> None:
        self._thread.join(timeout=timeout)

    def read_until_sentinel(self, sentinel: str, deadline: float) -> list[str]:
        lines: list[str] = []
        total_bytes = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"ExifTool timed out waiting for {sentinel}")
            try:
                item = self._queue.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError(f"ExifTool timed out waiting for {sentinel}") from exc
            if item is None:
                raise RuntimeError("ExifTool process stream closed unexpectedly.")
            if item.strip() == sentinel:
                return lines
            total_bytes += len(item.encode("utf-8", errors="replace"))
            if total_bytes > MAX_EXIFTOOL_OUTPUT_BYTES:
                raise RuntimeError(
                    f"ExifTool output exceeded {MAX_EXIFTOOL_OUTPUT_BYTES} byte buffer limit."
                )
            lines.append(item)


class ExifToolBatchAdapter:
    """Coordinator holding ONE persistent `exiftool -stay_open True` process (SIMP-004)."""

    def __init__(
        self,
        executable: str = "exiftool",
        chunk_size: int = 64,
        chunk_timeout_sec: float = 30.0,
    ) -> None:
        self.executable = executable
        self.chunk_size = max(1, chunk_size)
        self.chunk_timeout_sec = chunk_timeout_sec
        self._proc: subprocess.Popen[str] | None = None
        self._stdout_reader: _StreamReader | None = None
        self._stderr_reader: _StreamReader | None = None
        self._counter = itertools.count(1)
        self._lock = threading.Lock()

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None and self._proc.poll() is None else None

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        cmd = [
            self.executable,
            "-stay_open",
            "True",
            "-@",
            "-",
            "-common_args",
            "-charset",
            "filename=UTF8",
            "-charset",
            "iptc=UTF8",
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            raise ExternalToolError(f"Failed to start {self.executable}: {exc}") from exc
        assert self._proc.stdout is not None and self._proc.stderr is not None
        self._stdout_reader = _StreamReader(self._proc.stdout)
        self._stderr_reader = _StreamReader(self._proc.stderr)

    def close(self) -> None:
        proc = self._proc
        stdout_reader = self._stdout_reader
        stderr_reader = self._stderr_reader
        if proc is None:
            return
        self._proc = None
        self._stdout_reader = None
        self._stderr_reader = None
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write("-stay_open\nFalse\n")
                proc.stdin.flush()
                proc.wait(timeout=3.0)
        except Exception:
            proc.kill()
            proc.wait(timeout=3.0)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError, ValueError):
                        stream.close()
            if stdout_reader is not None:
                stdout_reader.join(0.2)
            if stderr_reader is not None:
                stderr_reader.join(0.2)

    def _restart(self) -> None:
        self.close()
        self.start()

    def __enter__(self) -> ExifToolBatchAdapter:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _execute_stay_open(self, args: Sequence[str], timeout: float) -> tuple[str, str]:
        self.start()
        assert self._proc is not None and self._proc.stdin is not None
        assert self._stdout_reader is not None and self._stderr_reader is not None

        exec_id = next(self._counter)
        tok = f"{exec_id}{secrets.randbelow(10**12):012d}"
        sentinel = f"{{ready{tok}}}"
        payload_lines = [
            *args,
            "-echo4",
            sentinel,
            f"-execute{tok}\n",
        ]
        self._proc.stdin.write("\n".join(payload_lines))
        self._proc.stdin.flush()

        deadline = time.monotonic() + timeout
        stdout_lines = self._stdout_reader.read_until_sentinel(sentinel, deadline)
        stderr_lines = self._stderr_reader.read_until_sentinel(sentinel, deadline)
        return "".join(stdout_lines), "".join(stderr_lines)

    def _read_single_direct_execve(self, path: Path) -> dict[str, Any]:
        """Fallback for paths with \\n or \\r (never streamed onto -@ - stdin)."""
        abs_path = _canonicalize_for_execve(path)
        try:
            proc = subprocess.run(
                [
                    self.executable,
                    "-charset",
                    "filename=UTF8",
                    "-charset",
                    "iptc=UTF8",
                    "-G1",
                    "-a",
                    "-s",
                    "-n",
                    "-json",
                    abs_path,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.chunk_timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ExifToolCorruptedFileError(f"ExifTool timed out reading {path}") from exc
        except OSError as exc:
            raise ExternalToolError(f"Failed executing {self.executable}: {exc}") from exc
        err = classify_exiftool_error(proc.stderr, proc.returncode)
        if err is not None:
            raise err
        try:
            records = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ExifToolCorruptedFileError(f"Invalid ExifTool JSON output: {exc}") from exc
        if not isinstance(records, list) or not records or not isinstance(records[0], dict):
            raise ExifToolCorruptedFileError(f"Missing ExifTool record for {path}")
        rec = dict(records[0])
        rec_err = _extract_record_error(rec)
        if rec_err is not None:
            raise rec_err
        return rec

    def read_tags(self, path: Path) -> dict[str, Any]:
        """Read -G1 -a -s -n JSON metadata for a single file."""
        tags_map, errors_map = self.read_tags_batch([path])
        if path in errors_map:
            raise errors_map[path]
        return tags_map[path]

    def read_tags_batch(
        self, paths: Sequence[Path]
    ) -> tuple[dict[Path, dict[str, Any]], dict[Path, Exception]]:
        """Read -G1 -a -s -n JSON metadata across paths using chunked single process."""
        results: dict[Path, dict[str, Any]] = {}
        errors: dict[Path, Exception] = {}

        stream_paths: list[tuple[Path, str]] = []
        for p in paths:
            try:
                abs_p = self._validate_regular_raw_lstat(p)
            except ExifToolSystemIOError:
                raise
            except Exception as exc:
                errors[p] = exc
                continue
            if _has_line_control_chars(abs_p):
                try:
                    results[p] = self._read_single_direct_execve(p)
                except ExifToolSystemIOError:
                    raise
                except Exception as exc:
                    errors[p] = exc
            else:
                stream_paths.append((p, abs_p))

        for offset in range(0, len(stream_paths), self.chunk_size):
            chunk = stream_paths[offset : offset + self.chunk_size]
            self._process_read_chunk(chunk, results, errors)

        return results, errors

    def _process_read_chunk(
        self,
        chunk: list[tuple[Path, str]],
        results: dict[Path, dict[str, Any]],
        errors: dict[Path, Exception],
    ) -> None:
        cmd_args = ["-q", "-G1", "-a", "-s", "-n", "-json", *(abs_p for _, abs_p in chunk)]
        chunk_failed = False
        stdout_text = ""
        stderr_text = ""
        with self._lock:
            try:
                stdout_text, stderr_text = self._execute_stay_open(
                    cmd_args, timeout=self.chunk_timeout_sec
                )
            except (TimeoutError, RuntimeError, OSError):
                self._restart()
                chunk_failed = True

        # Always fall back OUTSIDE self._lock to avoid self-deadlock
        if chunk_failed:
            self._fallback_single_reads(chunk, results, errors)
            return

        if stderr_text.strip():
            classified = classify_exiftool_error(stderr_text)
            if isinstance(classified, ExifToolSystemIOError):
                raise classified
            self._fallback_single_reads(chunk, results, errors)
            return

        try:
            records = json.loads(stdout_text)
        except json.JSONDecodeError:
            self._fallback_single_reads(chunk, results, errors)
            return

        if not isinstance(records, list) or len(records) != len(chunk):
            self._fallback_single_reads(chunk, results, errors)
            return

        for (orig_path, _), rec in zip(chunk, records, strict=True):
            if isinstance(rec, dict):
                rec_err = _extract_record_error(rec)
                if rec_err is not None:
                    errors[orig_path] = rec_err
                else:
                    results[orig_path] = dict(rec)
            else:
                errors[orig_path] = ExifToolCorruptedFileError("Malformed ExifTool record")

    def _fallback_single_reads(
        self,
        chunk: list[tuple[Path, str]],
        results: dict[Path, dict[str, Any]],
        errors: dict[Path, Exception],
    ) -> None:
        for orig_path, abs_p in chunk:
            with self._lock:
                try:
                    stdout_text, stderr_text = self._execute_stay_open(
                        ["-G1", "-a", "-s", "-n", "-json", abs_p],
                        timeout=self.chunk_timeout_sec,
                    )
                except (TimeoutError, RuntimeError, OSError) as exc:
                    self._restart()
                    errors[orig_path] = ExifToolCorruptedFileError(str(exc))
                    continue

            classified = classify_exiftool_error(stderr_text)
            if isinstance(classified, ExifToolSystemIOError):
                raise classified
            if classified is not None:
                errors[orig_path] = classified
                continue
            try:
                parsed = json.loads(stdout_text)
                if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                    rec = dict(parsed[0])
                    rec_err = _extract_record_error(rec)
                    if rec_err is not None:
                        errors[orig_path] = rec_err
                    else:
                        results[orig_path] = rec
                else:
                    errors[orig_path] = ExifToolCorruptedFileError(
                        f"Empty ExifTool output for {orig_path}"
                    )
            except json.JSONDecodeError as exc:
                errors[orig_path] = ExifToolCorruptedFileError(str(exc))

    def write_tags_staged(
        self,
        staged_path: Path,
        tags: Mapping[str, str],
        *,
        is_xmp: bool = False,
    ) -> None:
        """Write tags losslessly onto a staged file or .xmp (never RAW or .avi/.mpg/.mpeg)."""
        ext = staged_path.suffix.lower()
        if not is_xmp and ext in _NON_MUTATED_MEDIA_EXTS:
            raise ExifToolDisallowedMutationError(
                f"Direct ExifTool write forbidden on non-mutated media format: {ext}"
            )
        if not tags:
            return

        abs_path = _canonicalize_for_execve(staged_path)
        if _has_line_control_chars(abs_path):
            raise ExifToolCorruptedFileError("Control characters forbidden in staged path.")

        tag_args: list[str] = ["-overwrite_original"]
        for key, value in tags.items():
            if not _VALID_TAG_KEY_RE.match(key):
                raise ValueError(f"Invalid ExifTool tag key: {key!r}")
            if _has_line_control_chars(value):
                raise ValueError(f"Control character forbidden in ExifTool tag {key!r}")
            tag_args.append(f"-{key}={value}")
        tag_args.append(abs_path)

        with self._lock:
            try:
                stdout_text, stderr_text = self._execute_stay_open(
                    tag_args, timeout=self.chunk_timeout_sec
                )
            except (TimeoutError, RuntimeError, OSError) as exc:
                self._restart()
                raise ExifToolCorruptedFileError(f"ExifTool write failed: {exc}") from exc
            finally:
                self._cleanup_exiftool_temps(staged_path)

        classified = classify_exiftool_error(stderr_text)
        if classified is not None:
            raise classified
        if "0 image files updated" in stdout_text:
            raise ExifToolCorruptedFileError(
                f"ExifTool updated 0 files for {staged_path}: {stdout_text.strip()}"
            )

    @staticmethod
    def _cleanup_exiftool_temps(staged_path: Path) -> None:
        for suffix in ("_original", "_exiftool_tmp"):
            candidate = Path(f"{staged_path}{suffix}")
            if candidate.exists():
                with contextlib.suppress(OSError):
                    candidate.unlink()

    @staticmethod
    def _validate_regular_raw_lstat(raw_path: Path) -> str:
        import stat as _stat

        try:
            lst = raw_path.lstat()
        except OSError as exc:
            if exc.errno in VOLUME_IO_ERRNOS:
                raise ExifToolSystemIOError(
                    f"Volume I/O stating RAW file {raw_path}: {exc}"
                ) from exc
            raise ExifToolCorruptedFileError(f"Unreadable RAW file {raw_path}: {exc}") from exc
        if _stat.S_ISLNK(lst.st_mode) or not _stat.S_ISREG(lst.st_mode):
            raise ExifToolCorruptedFileError(
                f"Refusing non-regular or symlink RAW path: {raw_path}"
            )
        return _canonicalize_for_execve(raw_path)

    def extract_raw_preview(self, raw_path: Path) -> bytes | None:
        """Extract embedded PreviewImage or JpgFromRaw bytes without Bayer demosaic."""
        abs_path = self._validate_regular_raw_lstat(raw_path)
        for tag in ("-PreviewImage", "-JpgFromRaw"):
            try:
                proc = run_bounded_subprocess(
                    [self.executable, "-b", tag, abs_path],
                    timeout_sec=self.chunk_timeout_sec,
                    max_stdout_bytes=MAX_EXIFTOOL_OUTPUT_BYTES,
                )
            except VolumeIOError as exc:
                raise ExifToolSystemIOError(str(exc)) from exc
            except BoundedSubprocessTimeoutError as exc:
                raise ExifToolCorruptedFileError(
                    f"ExifTool timed out extracting preview for {raw_path}"
                ) from exc
            except BoundedSubprocessOutputLimitError as exc:
                raise ExifToolCorruptedFileError(
                    f"Extracted preview exceeded {MAX_EXIFTOOL_OUTPUT_BYTES} byte limit: {raw_path}"
                ) from exc
            except OSError as exc:
                raise ExternalToolError(f"Failed executing {self.executable}: {exc}") from exc
            err = classify_exiftool_error(
                proc.stderr.decode("utf-8", errors="replace"), proc.returncode
            )
            if isinstance(err, ExifToolSystemIOError):
                raise err
            if isinstance(err, ExifToolCorruptedFileError):
                raise err
            if proc.stdout:
                return proc.stdout
        return None

    def extract_raw_previews_batch(
        self,
        paths: Sequence[Path],
        *,
        batch_size: int = 16,
    ) -> tuple[dict[Path, bytes | None], dict[Path, Exception]]:
        """Extract PreviewImage/JpgFromRaw bytes across RAWs using persistent -stay_open."""
        results: dict[Path, bytes | None] = {}
        errors: dict[Path, Exception] = {}
        stream_paths: list[tuple[Path, str]] = []

        for p in paths:
            try:
                abs_p = self._validate_regular_raw_lstat(p)
            except ExifToolSystemIOError:
                raise
            except Exception as exc:
                errors[p] = exc
                continue
            if _has_line_control_chars(abs_p):
                try:
                    results[p] = self.extract_raw_preview(p)
                except ExifToolSystemIOError:
                    raise
                except Exception as exc:
                    errors[p] = exc
            else:
                stream_paths.append((p, abs_p))

        step = max(1, min(batch_size, self.chunk_size))
        for offset in range(0, len(stream_paths), step):
            chunk = stream_paths[offset : offset + step]
            cmd_args = ["-q", "-json", "-b", "-PreviewImage", "-JpgFromRaw", *(a for _, a in chunk)]
            chunk_failed = False
            stdout_text = ""
            stderr_text = ""
            with self._lock:
                try:
                    stdout_text, stderr_text = self._execute_stay_open(
                        cmd_args, timeout=self.chunk_timeout_sec
                    )
                except (TimeoutError, RuntimeError, OSError):
                    self._restart()
                    chunk_failed = True

            if chunk_failed:
                self._fallback_single_raw_previews(chunk, results, errors)
                continue

            if stderr_text.strip():
                classified = classify_exiftool_error(stderr_text)
                if isinstance(classified, ExifToolSystemIOError):
                    raise classified
                self._fallback_single_raw_previews(chunk, results, errors)
                continue

            try:
                records = json.loads(stdout_text)
            except json.JSONDecodeError:
                self._fallback_single_raw_previews(chunk, results, errors)
                continue

            if not isinstance(records, list) or len(records) != len(chunk):
                self._fallback_single_raw_previews(chunk, results, errors)
                continue

            for (orig_path, _), rec in zip(chunk, records, strict=True):
                if not isinstance(rec, dict):
                    errors[orig_path] = ExifToolCorruptedFileError("Malformed ExifTool record")
                    continue
                rec_err = _extract_record_error(rec)
                if rec_err is not None:
                    errors[orig_path] = rec_err
                    continue
                preview_payload: bytes | None = None
                for tag_key in ("PreviewImage", "JpgFromRaw"):
                    raw_val = rec.get(tag_key)
                    if not isinstance(raw_val, str) or not raw_val:
                        continue
                    if raw_val.startswith("base64:"):
                        try:
                            decoded = base64.b64decode(raw_val[7:], validate=False)
                        except ValueError as exc:
                            errors[orig_path] = ExifToolCorruptedFileError(
                                f"Invalid base64 preview payload for {orig_path}: {exc}"
                            )
                            preview_payload = b""
                            break
                        if decoded:
                            preview_payload = decoded
                            break
                    else:
                        encoded = raw_val.encode("utf-8", errors="ignore")
                        if encoded:
                            preview_payload = encoded
                            break
                if orig_path not in errors:
                    results[orig_path] = preview_payload if preview_payload else None

        return results, errors

    def _fallback_single_raw_previews(
        self,
        chunk: list[tuple[Path, str]],
        results: dict[Path, bytes | None],
        errors: dict[Path, Exception],
    ) -> None:
        for orig_path, _abs_p in chunk:
            try:
                results[orig_path] = self.extract_raw_preview(orig_path)
            except ExifToolSystemIOError:
                raise
            except Exception as exc:
                errors[orig_path] = exc
