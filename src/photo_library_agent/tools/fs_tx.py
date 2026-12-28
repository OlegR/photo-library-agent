"""ReadOnlyArchiveFS proxy and non-overwriting AtomicFS primitives (DEC-037, DEC-044)."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import unicodedata
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

from photo_library_agent.contracts import is_os_junk, normalize_nfc
from photo_library_agent.errors import PolicyError, VolumeIOError

_HASH_CHUNK_BYTES = 65536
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


def _translate_os_error(exc: OSError, context: str) -> OSError:
    if exc.errno in _VOLUME_IO_ERRNOS:
        raise VolumeIOError(f"{context}: {exc}") from exc
    return exc


def _open_regular_readonly(path: Path) -> BinaryIO:
    """Open path strictly read-only without following symlinks, verifying S_ISREG."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _translate_os_error(exc, f"Opening {path} failed") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PolicyError(f"Non-regular file rejected: {path}")
        return os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise


class ReadOnlyArchiveFS:
    """Capability proxy exposing strictly read-only operations on <ARCHIVE_ROOT>."""

    def __init__(self, archive_root: Path) -> None:
        self._root = archive_root.resolve(strict=False)

    @property
    def root(self) -> Path:
        return self._root

    def _resolve_inside(self, rel_path: str) -> Path:
        norm = normalize_nfc(rel_path)
        for variant in dict.fromkeys((rel_path, norm, unicodedata.normalize("NFD", rel_path))):
            candidate = (self._root / variant).resolve(strict=False)
            if not candidate.is_relative_to(self._root):
                raise PolicyError(f"Archive path {rel_path!r} escapes archive_root.")
            if candidate.exists():
                return candidate
        fallback = (self._root / norm).resolve(strict=False)
        if not fallback.is_relative_to(self._root):
            raise PolicyError(f"Archive path {rel_path!r} escapes archive_root.")
        return fallback

    def resolve_readonly_path(self, rel_path: str) -> Path:
        """Resolve an archive relative POSIX path strictly inside archive_root."""
        return self._resolve_inside(rel_path)

    def walk_archive(self) -> Iterator[tuple[str, Path, os.stat_result]]:
        """Yield (NFC relative POSIX path, absolute Path, lstat_result) read-only."""
        if not self._root.exists():
            return
        for dirpath, dirnames, filenames in os.walk(self._root, followlinks=False):
            dirnames.sort()
            filenames.sort()
            dir_p = Path(dirpath)
            for name in filenames:
                if is_os_junk(name):
                    continue
                abs_p = dir_p / name
                try:
                    lst = abs_p.lstat()
                except OSError:
                    continue
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                    continue
                resolved = abs_p.resolve(strict=False)
                if not resolved.is_relative_to(self._root):
                    continue
                rel_posix = unicodedata.normalize("NFC", abs_p.relative_to(self._root).as_posix())
                yield rel_posix, abs_p, lst

    def exists(self, rel_path: str) -> bool:
        return self._resolve_inside(rel_path).exists()

    def stat(self, rel_path: str) -> os.stat_result:
        return self._resolve_inside(rel_path).lstat()

    def open_rb(self, rel_path: str) -> BinaryIO:
        return _open_regular_readonly(self._resolve_inside(rel_path))

    def sha256_file(self, rel_path: str) -> str:
        target = self._resolve_inside(rel_path)
        return AtomicFS.sha256_file(target)

    def sha256_path(self, abs_path: Path) -> str:
        """Hash a walked archive path after verifying containment strictly inside archive_root."""
        resolved = abs_path.resolve(strict=False)
        if not resolved.is_relative_to(self._root):
            raise PolicyError(f"Archive path {abs_path} escapes archive_root.")
        return AtomicFS.sha256_file(abs_path)


class AtomicFS:
    """Non-overwriting atomic link/copy primitives for Stage 8 and Crash-Reconcile."""

    @staticmethod
    def sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        try:
            with _open_regular_readonly(path) as fh:
                while chunk := fh.read(_HASH_CHUNK_BYTES):
                    digest.update(chunk)
        except OSError as exc:
            raise _translate_os_error(exc, f"Hashing failed for {path}") from exc
        return digest.hexdigest()

    @staticmethod
    def same_inode(path_a: Path, path_b: Path) -> bool:
        try:
            st_a = path_a.lstat()
            st_b = path_b.lstat()
        except OSError:
            return False
        return st_a.st_dev == st_b.st_dev and st_a.st_ino == st_b.st_ino

    @staticmethod
    def ensure_dir(path: Path, mode: int = 0o755) -> None:
        try:
            path.mkdir(parents=True, exist_ok=True, mode=mode)
        except OSError as exc:
            raise _translate_os_error(exc, f"Failed creating directory {path}") from exc

    @classmethod
    def ensure_parent_dir(cls, dst: Path, mode: int = 0o755) -> None:
        cls.ensure_dir(dst.parent, mode=mode)

    @classmethod
    def _stream_copy_partial(cls, src: Path, dst_dir: Path) -> tuple[Path, str]:
        partial = dst_dir / f".__agent_{uuid.uuid4().hex}.partial"
        digest = hashlib.sha256()
        try:
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError as exc:
            raise _translate_os_error(exc, f"Failed opening partial file {partial}") from exc

        try:
            with os.fdopen(fd, "wb") as out_fh, _open_regular_readonly(src) as in_fh:
                src_st = os.fstat(in_fh.fileno())
                while chunk := in_fh.read(_HASH_CHUNK_BYTES):
                    out_fh.write(chunk)
                    digest.update(chunk)
                out_fh.flush()
                os.fsync(out_fh.fileno())
            os.utime(partial, ns=(src_st.st_atime_ns, src_st.st_mtime_ns))
            expected_sha = digest.hexdigest()
            actual_sha = cls.sha256_file(partial)
            if actual_sha != expected_sha:
                raise VolumeIOError(f"Checksum mismatch copying {src} -> {partial}")
            return partial, expected_sha
        except Exception as exc:
            cls.unlink_if_exists(partial)
            if isinstance(exc, OSError) and not isinstance(exc, VolumeIOError):
                raise _translate_os_error(exc, f"Stream copy failed {src} -> {partial}") from exc
            raise

    @classmethod
    def copy_to_staged(cls, src: Path, staged_dst: Path) -> str:
        """Atomically copy src into staged_dst via .__agent_<uuid>.partial + os.link."""
        cls.ensure_parent_dir(staged_dst, mode=0o700)
        partial, digest_hex = cls._stream_copy_partial(src, staged_dst.parent)
        try:
            os.link(partial, staged_dst)
        except FileExistsError:
            cls.unlink_if_exists(partial)
            raise
        except OSError as exc:
            cls.unlink_if_exists(partial)
            raise _translate_os_error(exc, f"Failed linking staged copy {staged_dst}") from exc
        cls.unlink_if_exists(partial)
        return digest_hex

    @classmethod
    def link_no_overwrite(
        cls, src: Path, dst: Path, *, keep_exdev_partial: bool = False
    ) -> Path | None:
        """Non-overwriting link/copy from src to dst WITHOUT unlinking src (DEC-037).

        Verifies src is a regular non-symlink file before linking. On EXDEV, optionally
        retains the destination-volume .__agent_<uuid>.partial witness if keep_exdev_partial=True.
        """
        try:
            src_lst = src.lstat()
        except OSError as exc:
            raise _translate_os_error(exc, f"Failed stating source {src}") from exc
        if stat.S_ISLNK(src_lst.st_mode) or not stat.S_ISREG(src_lst.st_mode):
            raise PolicyError(f"Refusing to link non-regular/symlink source: {src}")

        cls.ensure_parent_dir(dst)
        if dst.exists() or dst.is_symlink():
            raise FileExistsError(f"Destination already exists: {dst}")

        try:
            os.link(src, dst)
            return None
        except FileExistsError:
            raise
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise _translate_os_error(exc, f"Atomic link failed {src} -> {dst}") from exc

        partial, _sha = cls._stream_copy_partial(src, dst.parent)
        try:
            os.link(partial, dst)
        except FileExistsError:
            cls.unlink_if_exists(partial)
            raise
        except OSError as exc:
            cls.unlink_if_exists(partial)
            raise _translate_os_error(exc, f"Cross-volume link failed {partial} -> {dst}") from exc
        if keep_exdev_partial:
            return partial
        cls.unlink_if_exists(partial)
        return None

    @classmethod
    def move_no_overwrite(cls, src: Path, dst: Path) -> str:
        """Non-overwriting move: link_no_overwrite + hash verification + unlink(src)."""
        src_sha = cls.sha256_file(src)
        cls.link_no_overwrite(src, dst)
        dst_sha = cls.sha256_file(dst)
        if dst_sha != src_sha:
            raise VolumeIOError(f"Destination hash verification failed for {dst}")
        cls.unlink_if_exists(src)
        return dst_sha

    @staticmethod
    def unlink_if_exists(path: Path) -> bool:
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise _translate_os_error(exc, f"Failed unlinking {path}") from exc

    @staticmethod
    def cleanup_empty_dirs(root: Path) -> int:
        """Remove empty subdirectories inside root (never root itself or symlinks)."""
        if root.is_symlink() or not root.exists():
            return 0
        removed = 0
        root_resolved = root.resolve(strict=False)
        for dirpath, _dirnames, _filenames in os.walk(root, topdown=False, followlinks=False):
            current = Path(dirpath)
            if current.is_symlink() or current.resolve(strict=False) == root_resolved:
                continue
            try:
                if not any(current.iterdir()):
                    current.rmdir()
                    removed += 1
            except OSError:
                pass
        return removed
