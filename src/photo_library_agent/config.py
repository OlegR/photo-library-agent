"""Runtime configuration, workspace profile storage, and CR-002 path resolution."""

from __future__ import annotations

import errno
import hashlib
import ipaddress
import math
import os
import re
import socket
import stat
import sys
import unicodedata
import uuid
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from photo_library_agent.errors import PolicyError, VolumeIOError

_OFFSET_RE = re.compile(r"^(?P<sign>[+-])(?P<hours>\d{2}):(?P<minutes>\d{2})$")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9_-]+")
_VOLUME_ERRNOS = frozenset(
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


class WorkspaceNotConfiguredError(PolicyError):
    """Raised when no saved workspace profile or required CLI/env roots exist."""


DEFAULT_VLM_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_VLM_MODEL = "qwen3-vl:2b"
_LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_loopback_http_url(raw_url: str) -> str:
    """Enforce strict loopback-only http:// endpoint with zero DNS rebinding (ADR-005)."""
    candidate = raw_url.strip()
    if not candidate:
        raise PolicyError("VLM base URL cannot be empty.")
    parsed = urlparse(candidate)
    if parsed.scheme.lower() != "http":
        raise PolicyError(
            f"VLM endpoint must use plain loopback http:// (got scheme={parsed.scheme!r})."
        )
    if parsed.username is not None or parsed.password is not None:
        raise PolicyError("VLM endpoint must not include embedded credentials.")
    if parsed.query or parsed.fragment:
        raise PolicyError("VLM endpoint must not contain query parameters or URL fragments.")
    hostname = parsed.hostname
    if not hostname:
        raise PolicyError(f"VLM endpoint missing hostname: {raw_url!r}")
    host_norm = hostname.lower()
    if host_norm not in _LOOPBACK_HOSTNAMES:
        raise PolicyError(
            "VLM endpoint must target local loopback (127.0.0.1, localhost, ::1); "
            f"got {hostname!r}."
        )
    try:
        port = parsed.port
    except ValueError as exc:
        raise PolicyError(f"Invalid port in VLM endpoint {raw_url!r}: {exc}") from exc
    if port is not None and (port < 1 or port > 65535):
        raise PolicyError(f"VLM port out of range [1..65535]: {port}")

    try:
        addr = ipaddress.ip_address(host_norm)
    except ValueError:
        try:
            infos = socket.getaddrinfo(host_norm, port or 11434, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise PolicyError(f"Unable to resolve loopback VLM host {host_norm!r}: {exc}") from exc
        if not infos:
            raise PolicyError(
                f"No loopback addresses resolved for VLM host {host_norm!r}."
            ) from None
        for _family, _socktype, _proto, _canon, sockaddr in infos:
            resolved_ip_raw = str(sockaddr[0]).split("%", 1)[0]
            try:
                resolved_addr = ipaddress.ip_address(resolved_ip_raw)
            except ValueError as exc:
                raise PolicyError(
                    f"Non-IP resolution {resolved_ip_raw!r} for VLM host {host_norm!r}."
                ) from exc
            if not resolved_addr.is_loopback:
                raise PolicyError(
                    f"VLM host {host_norm!r} resolved to non-loopback address {resolved_ip_raw!r}."
                ) from None
    else:
        if not addr.is_loopback:
            raise PolicyError(f"VLM IP {addr} is not a loopback address.")

    host_fmt = f"[{host_norm}]" if ":" in host_norm else host_norm
    port_part = f":{port}" if port is not None else ""
    clean_path = parsed.path.rstrip("/")
    return f"http://{host_fmt}{port_part}{clean_path}"


def resolve_loopback_http_target(raw_url: str) -> tuple[str, str]:
    """Validate raw_url and return (literal_loopback_base_url, host_header) without DNS TOCTOU."""
    normalized = validate_loopback_http_url(raw_url)
    parsed = urlparse(normalized)
    assert parsed.hostname is not None
    host_norm = parsed.hostname.lower()
    port = parsed.port
    port_part = f":{port}" if port is not None else ""
    clean_path = parsed.path.rstrip("/")

    try:
        ipaddress.ip_address(host_norm)
    except ValueError:
        try:
            infos = socket.getaddrinfo(host_norm, port or 11434, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise PolicyError(f"Unable to resolve loopback VLM host {host_norm!r}: {exc}") from exc
        pinned_ip: str | None = None
        for _family, _socktype, _proto, _canon, sockaddr in infos:
            resolved_ip_raw = str(sockaddr[0]).split("%", 1)[0]
            try:
                resolved_addr = ipaddress.ip_address(resolved_ip_raw)
            except ValueError as exc:
                raise PolicyError(
                    f"Non-IP resolution {resolved_ip_raw!r} for VLM host {host_norm!r}."
                ) from exc
            if not resolved_addr.is_loopback:
                raise PolicyError(
                    f"VLM host {host_norm!r} resolved to non-loopback address {resolved_ip_raw!r}."
                ) from None
            if pinned_ip is None:
                pinned_ip = str(resolved_addr)
        if pinned_ip is None:
            raise PolicyError(
                f"No loopback addresses resolved for VLM host {host_norm!r}."
            ) from None
        pinned_fmt = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
        return f"http://{pinned_fmt}{port_part}{clean_path}", f"{host_norm}{port_part}"

    host_fmt = f"[{host_norm}]" if ":" in host_norm else host_norm
    return normalized, f"{host_fmt}{port_part}"


def parse_timezone_spec(tz_spec: str | None) -> tzinfo_type:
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


from datetime import tzinfo as tzinfo_type  # noqa: E402


class RuntimeConfig(BaseModel):
    """Immutable workspace paths and runtime settings."""

    model_config = ConfigDict(frozen=True)

    archive_root: Path
    staging_root: Path
    data_dir: Path
    batch_tz: str | None = None
    vlm_base_url: str = DEFAULT_VLM_BASE_URL
    vlm_model: str = DEFAULT_VLM_MODEL
    vlm_timeout_sec: float = 30.0
    vlm_enabled: bool = True

    @field_validator("batch_tz")
    @classmethod
    def _validate_batch_tz(cls, value: str | None) -> str | None:
        if value is not None:
            parse_timezone_spec(value)
        return value

    @field_validator("vlm_base_url")
    @classmethod
    def _validate_vlm_base_url(cls, value: str) -> str:
        return validate_loopback_http_url(value)

    @field_validator("vlm_model")
    @classmethod
    def _validate_vlm_model(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise PolicyError("vlm_model cannot be empty.")
        return cleaned

    @field_validator("vlm_timeout_sec")
    @classmethod
    def _validate_vlm_timeout_sec(cls, value: float) -> float:
        fval = float(value)
        if not math.isfinite(fval) or fval <= 0:
            raise PolicyError("vlm_timeout_sec must be a positive finite number.")
        return fval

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


class WorkspaceProfile(BaseModel):
    """Saved workspace configuration persisted in profile.json (CR-002 / DEC-055)."""

    model_config = ConfigDict(frozen=True)

    version: int = 1
    library_root: Path
    incoming_root: Path
    data_dir: Path | None = None
    batch_tz: str | None = None
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    @field_validator("batch_tz")
    @classmethod
    def _validate_profile_tz(cls, value: str | None) -> str | None:
        if value is not None:
            parse_timezone_spec(value)
        return value


class WorkspaceResolution(BaseModel):
    """Resolved runtime configuration alongside provenance for config diagnostics."""

    model_config = ConfigDict(frozen=True)

    config: RuntimeConfig
    profile_path: Path
    profile_loaded: bool
    library_source: Literal["cli", "env", "profile"]
    incoming_source: Literal["cli", "env", "profile"]
    data_dir_source: Literal["cli", "env", "profile", "auto"]
    batch_tz_source: Literal["cli", "profile", "default"]
    legacy_sandbox_db_warning: str | None = None


class ConfigShowReport(BaseModel):
    """Read-only diagnostic output for `photo-agent config show`."""

    model_config = ConfigDict(frozen=True)

    configured: bool
    profile_path: str
    profile_exists: bool
    library_root: str | None = None
    incoming_root: str | None = None
    data_dir: str | None = None
    data_dir_auto_derived: bool = False
    batch_tz: str | None = None
    sources: dict[str, str] = Field(default_factory=dict)
    legacy_sandbox_db_warning: str | None = None
    error: str | None = None


class SetupResult(BaseModel):
    """Result summary emitted by `photo-agent setup`."""

    model_config = ConfigDict(frozen=True)

    profile_path: str
    library_root: str
    incoming_root: str
    data_dir: str
    data_dir_auto_derived: bool
    batch_tz: str | None = None
    warnings: list[str] = Field(default_factory=list)


def expand_user_path(path: Path) -> Path:
    """Expand leading '~' cleanly while keeping symlink status intact for Guardrails."""
    return path.expanduser()


def _resolved_key(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def assert_root_not_symlink_or_file(path: Path, label: str) -> Path:
    """Expand user path and reject symlinks or existing non-directory files."""
    expanded = expand_user_path(path)
    if expanded.is_symlink():
        raise PolicyError(f"{label} must not be a symlink: {expanded}")
    if expanded.exists() and not expanded.is_dir():
        raise PolicyError(f"{label} must be a directory, not a file: {expanded}")
    return expanded


def default_profile_path(
    explicit_profile: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve profile.json via --profile > PLA_PROFILE > XDG_CONFIG_HOME > ~/.config."""
    if explicit_profile is not None:
        return expand_user_path(explicit_profile)
    env_map = env if env is not None else os.environ
    pla_profile = env_map.get("PLA_PROFILE", "").strip()
    if pla_profile:
        return expand_user_path(Path(pla_profile))
    xdg_cfg = env_map.get("XDG_CONFIG_HOME", "").strip()
    if xdg_cfg:
        return expand_user_path(Path(xdg_cfg)) / "photo-library-agent" / "profile.json"
    return Path.home() / ".config" / "photo-library-agent" / "profile.json"


def derive_auto_data_dir(
    library_root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Deterministically derive OS app-data state directory for a photo library (CR-002)."""
    env_map = env if env is not None else os.environ
    resolved_lib = _resolved_key(library_root)
    raw_name = unicodedata.normalize("NFKD", resolved_lib.name).encode("ascii", "ignore").decode()
    slug = _SLUG_NON_ALNUM_RE.sub("-", raw_name.lower()).strip("-_")[:32].strip("-_") or "library"
    digest12 = hashlib.sha256(str(resolved_lib).encode("utf-8")).hexdigest()[:12]

    xdg_data = env_map.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        base = expand_user_path(Path(xdg_data)) / "photo-library-agent" / "libraries"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "photo-library-agent" / "libraries"
    else:
        base = Path.home() / ".local" / "share" / "photo-library-agent" / "libraries"
    return (base / f"{slug}-{digest12}").resolve(strict=False)


def _assert_profile_parent_not_symlink(profile_path: Path) -> None:
    if profile_path.is_symlink():
        raise PolicyError(f"Workspace profile path must not be a symlink: {profile_path}")
    if profile_path.parent.is_symlink():
        raise PolicyError(
            f"Workspace profile directory must not be a symlink: {profile_path.parent}"
        )


def load_workspace_profile(profile_path: Path) -> WorkspaceProfile | None:
    """Load profile.json strictly via O_NOFOLLOW; return None only when absent."""
    _assert_profile_parent_not_symlink(profile_path)
    if profile_path.exists() and profile_path.is_dir():
        raise PolicyError(f"Workspace profile path is a directory, not a file: {profile_path}")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(profile_path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PolicyError(f"Unable to read workspace profile {profile_path}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PolicyError(f"Workspace profile must be a regular file: {profile_path}")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            raw_json = fh.read(256 * 1024)
    except UnicodeDecodeError as exc:
        raise PolicyError(f"Workspace profile is not valid UTF-8 ({profile_path}): {exc}") from exc
    except OSError as exc:
        raise PolicyError(f"Unable to read workspace profile {profile_path}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)

    try:
        return WorkspaceProfile.model_validate_json(raw_json)
    except ValidationError as exc:
        raise PolicyError(f"Malformed workspace profile {profile_path}: {exc}") from exc


def save_workspace_profile(profile_path: Path, profile: WorkspaceProfile) -> None:
    """Atomically write profile.json with 0o600 permissions inside a 0o700 directory."""
    _assert_profile_parent_not_symlink(profile_path)
    if profile_path.exists() and profile_path.is_dir():
        raise PolicyError(f"Workspace profile path is a directory, not a file: {profile_path}")

    parent_existed = profile_path.parent.exists()
    try:
        profile_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not parent_existed or profile_path.parent.name == "photo-library-agent":
            with suppress(OSError):
                os.chmod(profile_path.parent, 0o700)
        _assert_profile_parent_not_symlink(profile_path)

        tmp_path = profile_path.parent / f".profile_{uuid.uuid4().hex}.tmp"
        payload = profile.model_dump_json(indent=2) + "\n"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, flags, 0o600)
    except OSError as exc:
        if exc.errno in _VOLUME_ERRNOS:
            raise VolumeIOError(
                f"Volume I/O error saving workspace profile {profile_path}: {exc}"
            ) from exc
        raise PolicyError(f"Unable to save workspace profile {profile_path}: {exc}") from exc

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, profile_path)
    except OSError as exc:
        with suppress(OSError):
            tmp_path.unlink()
        if exc.errno in _VOLUME_ERRNOS:
            raise VolumeIOError(
                f"Volume I/O error saving workspace profile {profile_path}: {exc}"
            ) from exc
        raise PolicyError(f"Unable to write workspace profile {profile_path}: {exc}") from exc
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise
    finally:
        if fd >= 0:
            os.close(fd)


def _resolve_aliased_field(
    *,
    cli_a: Path | None,
    name_a: str,
    cli_b: Path | None,
    name_b: str,
    env_a: str,
    env_b: str,
    env: Mapping[str, str],
) -> tuple[Path | None, Literal["cli", "env"] | None]:
    if cli_a is not None or cli_b is not None:
        exp_a = expand_user_path(cli_a) if cli_a is not None else None
        exp_b = expand_user_path(cli_b) if cli_b is not None else None
        if exp_a is not None and exp_b is not None and _resolved_key(exp_a) != _resolved_key(exp_b):
            raise PolicyError(
                f"Conflicting CLI flags {name_a}={exp_a} and {name_b}={exp_b} "
                "must resolve to the same directory."
            )
        if exp_a is not None and exp_a.is_symlink():
            return exp_a, "cli"
        if exp_b is not None and exp_b.is_symlink():
            return exp_b, "cli"
        chosen = exp_a if exp_a is not None else exp_b
        return chosen, "cli"

    raw_a = env.get(env_a, "").strip()
    raw_b = env.get(env_b, "").strip()
    path_a = expand_user_path(Path(raw_a)) if raw_a else None
    path_b = expand_user_path(Path(raw_b)) if raw_b else None
    if path_a is not None and path_b is not None and _resolved_key(path_a) != _resolved_key(path_b):
        raise PolicyError(
            f"Conflicting environment variables {env_a}={path_a} and {env_b}={path_b} "
            "must resolve to the same directory."
        )
    if path_a is not None and path_a.is_symlink():
        return path_a, "env"
    if path_b is not None and path_b.is_symlink():
        return path_b, "env"
    chosen = path_a if path_a is not None else path_b
    return (chosen, "env") if chosen is not None else (None, None)


def _legacy_sandbox_warning(
    *, data_dir: Path, data_dir_source: str, cwd: Path | None
) -> str | None:
    if data_dir_source != "auto":
        return None
    resolved_auto = data_dir.resolve(strict=False)
    if (resolved_auto / "library.db").exists():
        return None
    work_dir = cwd or Path.cwd()
    legacy_db = (work_dir / "sandbox" / "data" / "library.db").resolve(strict=False)
    if legacy_db.is_file() and resolved_auto != legacy_db.parent:
        return (
            f"Legacy database detected at {legacy_db} while auto-derived data_dir "
            f"({resolved_auto}) has no library.db yet. Pass '--data-dir ./sandbox/data' "
            "(or run 'photo-agent setup --data-dir ./sandbox/data') for M1.1 state."
        )
    return None


def resolve_cli_workspace(
    *,
    cli_library: Path | None = None,
    cli_archive_root: Path | None = None,
    cli_incoming: Path | None = None,
    cli_staging_root: Path | None = None,
    cli_data_dir: Path | None = None,
    cli_tz: str | None = None,
    cli_profile: Path | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> WorkspaceResolution:
    """Resolve effective workspace roots honoring CLI > Env > Profile > PolicyError (CR-002)."""
    env_map = env if env is not None else os.environ
    profile_path = default_profile_path(cli_profile, env=env_map)

    lib_override, lib_src = _resolve_aliased_field(
        cli_a=cli_library,
        name_a="--library",
        cli_b=cli_archive_root,
        name_b="--archive-root",
        env_a="PLA_LIBRARY",
        env_b="PLA_ARCHIVE_ROOT",
        env=env_map,
    )
    inc_override, inc_src = _resolve_aliased_field(
        cli_a=cli_incoming,
        name_a="--incoming",
        cli_b=cli_staging_root,
        name_b="--staging-root",
        env_a="PLA_INCOMING",
        env_b="PLA_STAGING_ROOT",
        env=env_map,
    )
    if cli_data_dir is not None:
        dat_override: Path | None = expand_user_path(cli_data_dir)
        dat_src: Literal["cli", "env"] | None = "cli"
    else:
        raw_dat = env_map.get("PLA_DATA_DIR", "").strip()
        if raw_dat:
            dat_override = expand_user_path(Path(raw_dat))
            dat_src = "env"
        else:
            dat_override = None
            dat_src = None

    profile = load_workspace_profile(profile_path)
    profile_loaded = profile is not None

    if lib_override is not None:
        assert lib_src is not None
        library_root = lib_override
        library_source: Literal["cli", "env", "profile"] = lib_src
        same_as_profile = profile is not None and _resolved_key(lib_override) == _resolved_key(
            profile.library_root
        )
        if profile is not None and not same_as_profile:
            if inc_override is None or inc_src is None:
                raise WorkspaceNotConfiguredError(
                    "Overriding --library / PLA_LIBRARY relative to saved profile requires "
                    "explicit --incoming / PLA_INCOMING."
                )
            incoming_root = inc_override
            incoming_source: Literal["cli", "env", "profile"] = inc_src
            if dat_override is not None and dat_src is not None:
                data_dir = dat_override
                data_dir_source: Literal["cli", "env", "profile", "auto"] = dat_src
            else:
                data_dir = derive_auto_data_dir(library_root, env=env_map)
                data_dir_source = "auto"
            effective_tz = cli_tz
            tz_source: Literal["cli", "profile", "default"] = (
                "cli" if cli_tz is not None else "default"
            )
        else:
            if inc_override is not None and inc_src is not None:
                incoming_root = inc_override
                incoming_source = inc_src
            elif profile is not None:
                incoming_root = expand_user_path(profile.incoming_root)
                incoming_source = "profile"
            else:
                raise WorkspaceNotConfiguredError(
                    "Missing --incoming / PLA_INCOMING workspace directory."
                )

            if dat_override is not None and dat_src is not None:
                data_dir = dat_override
                data_dir_source = dat_src
            elif profile is not None and profile.data_dir is not None:
                data_dir = expand_user_path(profile.data_dir)
                data_dir_source = "profile"
            else:
                data_dir = derive_auto_data_dir(library_root, env=env_map)
                data_dir_source = "auto"

            if cli_tz is not None:
                effective_tz = cli_tz
                tz_source = "cli"
            elif profile is not None and profile.batch_tz is not None:
                effective_tz = profile.batch_tz
                tz_source = "profile"
            else:
                effective_tz = None
                tz_source = "default"
    else:
        if profile is None:
            raise WorkspaceNotConfiguredError(
                "Workspace is not configured. Run 'photo-agent setup' or pass "
                "--library and --incoming (aliases: --archive-root, --staging-root)."
            )
        library_root = expand_user_path(profile.library_root)
        library_source = "profile"
        if inc_override is not None and inc_src is not None:
            incoming_root = inc_override
            incoming_source = inc_src
        else:
            incoming_root = expand_user_path(profile.incoming_root)
            incoming_source = "profile"

        if dat_override is not None and dat_src is not None:
            data_dir = dat_override
            data_dir_source = dat_src
        elif profile.data_dir is not None:
            data_dir = expand_user_path(profile.data_dir)
            data_dir_source = "profile"
        else:
            data_dir = derive_auto_data_dir(library_root, env=env_map)
            data_dir_source = "auto"

        if cli_tz is not None:
            effective_tz = cli_tz
            tz_source = "cli"
        elif profile.batch_tz is not None:
            effective_tz = profile.batch_tz
            tz_source = "profile"
        else:
            effective_tz = None
            tz_source = "default"

    assert_root_not_symlink_or_file(library_root, "library_root")
    assert_root_not_symlink_or_file(incoming_root, "incoming_root")
    assert_root_not_symlink_or_file(data_dir, "data_dir")

    try:
        vlm_url = env_map.get("PLA_VLM_URL", "").strip() or DEFAULT_VLM_BASE_URL
        vlm_model = env_map.get("PLA_VLM_MODEL", "").strip() or DEFAULT_VLM_MODEL
        vlm_enabled_raw = env_map.get("PLA_VLM_ENABLED", "").strip().lower()
        vlm_enabled = vlm_enabled_raw not in {"0", "false", "no", "off"}
        cfg = RuntimeConfig(
            archive_root=library_root,
            staging_root=incoming_root,
            data_dir=data_dir,
            batch_tz=effective_tz,
            vlm_base_url=vlm_url,
            vlm_model=vlm_model,
            vlm_enabled=vlm_enabled,
        )
    except (ValueError, ValidationError) as exc:
        raise PolicyError(f"Invalid workspace configuration: {exc}") from exc

    legacy_warn = _legacy_sandbox_warning(
        data_dir=data_dir,
        data_dir_source=data_dir_source,
        cwd=cwd,
    )
    return WorkspaceResolution(
        config=cfg,
        profile_path=profile_path,
        profile_loaded=profile_loaded,
        library_source=library_source,
        incoming_source=incoming_source,
        data_dir_source=data_dir_source,
        batch_tz_source=tz_source,
        legacy_sandbox_db_warning=legacy_warn,
    )
