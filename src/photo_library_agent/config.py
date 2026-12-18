"""Runtime configuration for Photo Library Organizer Agent (M1.1)."""

from __future__ import annotations

import re
from datetime import datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, field_validator

_OFFSET_RE = re.compile(r"^(?P<sign>[+-])(?P<hours>\d{2}):(?P<minutes>\d{2})$")


def parse_timezone_spec(tz_spec: str | None) -> tzinfo:
    """Resolve a timezone specification ('+02:00', 'UTC', IANA name) or host local timezone."""
    if tz_spec is None:
        local_tz = datetime.now().astimezone().tzinfo
        if local_tz is None:
            raise ValueError("Unable to determine local host timezone.")
        return local_tz

    cleaned = tz_spec.strip()
    if cleaned.upper() in {"Z", "UTC"}:
        return ZoneInfo("UTC")

    match = _OFFSET_RE.match(cleaned)
    if match:
        hours = int(match.group("hours"))
        minutes = int(match.group("minutes"))
        if hours > 23 or minutes > 59:
            raise ValueError(f"Invalid UTC offset timezone: {tz_spec!r}")
        from datetime import timedelta, timezone

        delta = timedelta(hours=hours, minutes=minutes)
        if match.group("sign") == "-":
            delta = -delta
        return timezone(delta)

    try:
        return ZoneInfo(cleaned)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid timezone specification: {tz_spec!r}") from exc


class RuntimeConfig(BaseModel):
    """Immutable workspace paths and runtime settings for M1.1 core."""

    model_config = ConfigDict(frozen=True)

    archive_root: Path
    staging_root: Path
    data_dir: Path
    batch_tz: str | None = None

    @field_validator("batch_tz")
    @classmethod
    def _validate_batch_tz(cls, value: str | None) -> str | None:
        if value is not None:
            parse_timezone_spec(value)
        return value

    @property
    def resolved_archive_root(self) -> Path:
        return self.archive_root.resolve(strict=False)

    @property
    def resolved_staging_root(self) -> Path:
        return self.staging_root.resolve(strict=False)

    @property
    def resolved_data_dir(self) -> Path:
        return self.data_dir.resolve(strict=False)

    @property
    def inbox_dir(self) -> Path:
        return self.resolved_staging_root / "_inbox"

    @property
    def needs_date_dir(self) -> Path:
        return self.resolved_staging_root / "_needs_date"

    @property
    def review_dir(self) -> Path:
        return self.resolved_staging_root / "_review"

    @property
    def tmp_staging_dir(self) -> Path:
        return self.resolved_staging_root / ".tmp_staging"

    @property
    def lock_file(self) -> Path:
        return self.resolved_staging_root / ".agent.lock"

    @property
    def db_path(self) -> Path:
        return self.resolved_data_dir / "library.db"

    def review_bucket_dir(self, bucket: str) -> Path:
        return self.review_dir / bucket
