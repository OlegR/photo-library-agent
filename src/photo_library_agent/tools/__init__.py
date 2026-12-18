"""Tools Facade adapters for M1.1 (MagicBytes, ExifTool, AtomicFS, ReadOnlyArchiveFS)."""

from photo_library_agent.tools.exiftool_adapter import (
    ExifToolBatchAdapter,
    ExifToolCorruptedFileError,
    ExifToolDisallowedMutationError,
    ExifToolSystemIOError,
    ExifToolUnsupportedTagError,
)
from photo_library_agent.tools.fs_tx import AtomicFS, ReadOnlyArchiveFS
from photo_library_agent.tools.magic_bytes import (
    ALLOWED_MEDIA_EXTS,
    PHOTO_EXTS,
    PHOTO_SELF_CONTAINED_EXTS,
    RAW_EXTS,
    VIDEO_EXTS,
    VIDEO_LEGACY_EXTS,
    VIDEO_SELF_CONTAINED_EXTS,
    MagicInspectionResult,
    inspect_magic_bytes,
    verify_exiftool_container_match,
)

__all__ = [
    "ALLOWED_MEDIA_EXTS",
    "PHOTO_EXTS",
    "PHOTO_SELF_CONTAINED_EXTS",
    "RAW_EXTS",
    "VIDEO_EXTS",
    "VIDEO_LEGACY_EXTS",
    "VIDEO_SELF_CONTAINED_EXTS",
    "AtomicFS",
    "ExifToolBatchAdapter",
    "ExifToolCorruptedFileError",
    "ExifToolDisallowedMutationError",
    "ExifToolSystemIOError",
    "ExifToolUnsupportedTagError",
    "MagicInspectionResult",
    "ReadOnlyArchiveFS",
    "inspect_magic_bytes",
    "verify_exiftool_container_match",
]
