"""Stage 5 Timestamp Extraction, Localization, Anomaly Detection & NeedsDate Resolution."""

from __future__ import annotations

import math
import re
import stat
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, cast

from timezonefinder import TimezoneFinder

from photo_library_agent.config import parse_timezone_spec
from photo_library_agent.contracts import (
    DatePrecision,
    DateSource,
    NeedsDateResolution,
    normalize_nfc,
    normalize_nfc_casefold,
)
from photo_library_agent.errors import PolicyError
from photo_library_agent.pipeline.stage1_hygiene import (
    PipelineCandidate,
    clean_tag_str,
    get_tag,
)
from photo_library_agent.tools.magic_bytes import (
    RAW_EXTS,
    VIDEO_EXTS,
    VIDEO_LEGACY_EXTS,
    VIDEO_SELF_CONTAINED_EXTS,
)

if TYPE_CHECKING:
    pass

TIER1_ANOMALIES = frozenset({"missing_date", "zero_date", "epoch_reset", "future_date", "pre_1995"})

_TIMEZONE_FINDER: TimezoneFinder | None = None

_EXIF_DT_RE = re.compile(
    r"^\s*(?P<y>\d{4})[:-](?P<m>\d{2})[:-](?P<d>\d{2})"
    r"(?:[T ](?P<H>\d{2}):(?P<M>\d{2}):(?P<S>\d{2})(?:\.\d+)?)?"
    r"(?P<tz>Z|[+-]\d{2}:?\d{2})?\s*$",
    re.IGNORECASE,
)
_GPS_TIME_RE = re.compile(r"^\s*(\d{1,2}):(\d{1,2}):(\d{1,2})(?:\.\d+)?\s*$")
_GPS_DATE_RE = re.compile(r"^\s*(\d{4})[:-](\d{2})[:-](\d{2})\s*$")

# Filename patterns per DEC-019
_FILENAME_PATTERNS = (
    re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2}) \((\d{2})-(\d{2})-(\d{2})\)(?:_\d{2,})?(?!\d)"),
    re.compile(
        r"(?<!\d)(?:IMG|PXL|VID)_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?:\d{3})?(?:_\d{2,})?(?:\(\d+\))?(?!\d)"
    ),
    re.compile(r"(?<!\d)(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})(?!\d)"),
    re.compile(
        r"WhatsApp (?:Image|Video) (\d{4})-(\d{2})-(\d{2}) at "
        r"(\d{2})\.(\d{2})\.(\d{2})(?: \(\d+\))?(?!\d)"
    ),
    re.compile(r"photo_(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})(?!\d)"),
)

_CLOCK_SHIFT_HMS_RE = re.compile(r"^(?P<sign>[+-])(?P<h>\d{1,2}):(?P<m>\d{2})(?::(?P<s>\d{2}))?$")
_CLOCK_SHIFT_TOKEN_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_APPROX_DAY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_APPROX_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
_APPROX_YEAR_RE = re.compile(r"^(\d{4})$")


@dataclass(frozen=True, slots=True)
class ParsedExifTime:
    """Structured parse of an EXIF / QuickTime / XMP timestamp value."""

    raw_str: str
    is_zero: bool
    is_valid: bool
    naive_dt: datetime | None = None
    tz_offset: timedelta | None = None
    explicit_utc: bool = False
    offset_str: str | None = None

    def to_localized(
        self,
        tz_info: tzinfo,
        *,
        naive_is_utc: bool = False,
        convert_explicit_utc: bool = False,
    ) -> datetime:
        assert self.naive_dt is not None
        if self.tz_offset is not None:
            if self.explicit_utc and convert_explicit_utc:
                return self.naive_dt.replace(tzinfo=UTC).astimezone(tz_info)
            return self.naive_dt.replace(tzinfo=_tz_from_offset(self.tz_offset))
        if naive_is_utc:
            return self.naive_dt.replace(tzinfo=UTC).astimezone(tz_info)
        return self.naive_dt.replace(tzinfo=tz_info)

    def to_utc(self, default_tz: tzinfo, *, naive_is_utc: bool = False) -> datetime:
        assert self.naive_dt is not None
        if self.tz_offset is not None:
            return self.naive_dt.replace(tzinfo=_tz_from_offset(self.tz_offset)).astimezone(UTC)
        if naive_is_utc:
            return self.naive_dt.replace(tzinfo=UTC)
        return self.naive_dt.replace(tzinfo=default_tz).astimezone(UTC)


def _tz_from_offset(offset: timedelta) -> tzinfo:
    from datetime import timezone

    return timezone(offset)


def format_tz_offset(dt: datetime) -> str:
    """Format a timezone-aware datetime's UTC offset as '+HH:MM' / '-HH:MM'."""
    offset = dt.utcoffset() or timedelta(0)
    total_mins = int(offset.total_seconds() // 60)
    sign = "+" if total_mins >= 0 else "-"
    abs_mins = abs(total_mins)
    return f"{sign}{abs_mins // 60:02d}:{abs_mins % 60:02d}"


def _get_timezone_finder() -> TimezoneFinder:
    global _TIMEZONE_FINDER
    if _TIMEZONE_FINDER is None:
        _TIMEZONE_FINDER = TimezoneFinder(in_memory=False)
    return _TIMEZONE_FINDER


def resolve_target_tz(
    batch_tz: str | None,
    gps_coords: tuple[float, float] | None,
) -> tuple[tzinfo, str]:
    """Resolve DEC-021 timezone priority: batch_tz -> GPS offline tz -> host local tz."""
    if batch_tz is not None:
        return parse_timezone_spec(batch_tz), batch_tz
    if gps_coords is not None:
        lat, lon = gps_coords
        iana = _get_timezone_finder().timezone_at(lng=lon, lat=lat)
        if iana:
            return parse_timezone_spec(iana), iana
    local_dt = datetime.now().astimezone()
    assert local_dt.tzinfo is not None
    return local_dt.tzinfo, format_tz_offset(local_dt)


def parse_exif_datetime(raw: object, offset_hint: object = None) -> ParsedExifTime | None:
    """Parse ExifTool timestamp string (and optional OffsetTimeOriginal) strictly."""
    text = clean_tag_str(raw)
    if text is None:
        return None
    digits_only = "".join(ch for ch in text if ch.isdigit())
    if not digits_only or set(digits_only) == {"0"}:
        return ParsedExifTime(raw_str=text, is_zero=True, is_valid=False)
    match = _EXIF_DT_RE.match(text)
    if not match:
        return None
    y, m, d = int(match.group("y")), int(match.group("m")), int(match.group("d"))
    if y == 0 or m == 0 or d == 0:
        return ParsedExifTime(raw_str=text, is_zero=True, is_valid=False)
    H = int(match.group("H") or "0")
    M = int(match.group("M") or "0")
    S = int(match.group("S") or "0")
    try:
        naive_dt = datetime(y, m, d, H, M, S)
    except ValueError:
        return None

    tz_raw = match.group("tz") or clean_tag_str(offset_hint)
    tz_offset: timedelta | None = None
    explicit_utc = False
    offset_str: str | None = None
    if tz_raw:
        tz_clean = tz_raw.strip().upper()
        if tz_clean == "Z":
            tz_offset = timedelta(0)
            explicit_utc = True
            offset_str = "+00:00"
        elif re.match(r"^[+-]\d{2}:?\d{2}$", tz_clean):
            sign = -1 if tz_clean[0] == "-" else 1
            hh_mm = tz_clean[1:].replace(":", "")
            oh, om = int(hh_mm[:2]), int(hh_mm[2:])
            if oh <= 23 and om <= 59:
                tz_offset = timedelta(minutes=sign * (oh * 60 + om))
                explicit_utc = tz_offset == timedelta(0)
                offset_str = f"{tz_clean[0]}{oh:02d}:{om:02d}"

    return ParsedExifTime(
        raw_str=text,
        is_zero=False,
        is_valid=True,
        naive_dt=naive_dt,
        tz_offset=tz_offset,
        explicit_utc=explicit_utc,
        offset_str=offset_str,
    )


def parse_filename_timestamp(filename: str) -> datetime | None:
    """Extract calendar-validated local wall-clock timestamp from filename (DEC-019)."""
    nfc_name = normalize_nfc(filename)
    for pattern in _FILENAME_PATTERNS:
        match = pattern.search(nfc_name)
        if not match:
            continue
        vals = [int(g) for g in match.groups()]
        try:
            return datetime(vals[0], vals[1], vals[2], vals[3], vals[4], vals[5])
        except ValueError:
            continue
    return None


def _is_epoch_1970_or_1904(dt: datetime) -> bool:
    return (dt.year, dt.month, dt.day) in {(1970, 1, 1), (1904, 1, 1)}


def _is_epoch_reset_dt(dt: datetime, *, missing_camera: bool) -> bool:
    if _is_epoch_1970_or_1904(dt):
        return True
    if (dt.year, dt.month, dt.day) in {(1980, 1, 1), (2000, 1, 1)}:
        in_midnight_window = dt.hour == 0 and (dt.minute < 5 or (dt.minute == 5 and dt.second == 0))
        return in_midnight_window or missing_camera
    return False


@dataclass(frozen=True, slots=True)
class InitialDateExtraction:
    """Resolved primary date + anomaly details for a photo or video candidate."""

    resolved_local: datetime | None
    date_precision: DatePrecision | None
    date_source: DateSource | None
    original_exif_date: str | None
    target_tz: str
    requires_staged_write: bool
    has_valid_dto_for_exif_score: bool
    primary_internal_for_web: ParsedExifTime | None
    primary_xmp_for_web: ParsedExifTime | None
    primary_tag_utc: datetime | None
    filename_dt: datetime | None
    anomaly_reasons: list[str]
    needs_dto_create_alignment: bool
    has_confirmable_capture_tag: bool
    has_1970_or_1904_epoch: bool
    raw_explicit_offset_minutes: int | None


def _extract_photo_tags(
    tags: Mapping[str, object], xmp_tags: Mapping[str, object]
) -> dict[str, ParsedExifTime | None]:
    offset_hint = get_tag(tags, "ExifIFD:OffsetTimeOriginal", "EXIF:OffsetTimeOriginal")
    dto = parse_exif_datetime(
        get_tag(tags, "ExifIFD:DateTimeOriginal", "IFD0:DateTimeOriginal", "EXIF:DateTimeOriginal"),
        offset_hint=offset_hint,
    )
    create_date = parse_exif_datetime(
        get_tag(tags, "ExifIFD:CreateDate", "IFD0:CreateDate", "EXIF:CreateDate")
    )
    internal_xmp = parse_exif_datetime(
        get_tag(tags, "XMP-photoshop:DateCreated", "XMP:DateCreated")
    )
    sidecar_xmp = parse_exif_datetime(
        get_tag(xmp_tags, "XMP-photoshop:DateCreated", "XMP:DateCreated")
    )
    return {
        "dto": dto,
        "create_date": create_date,
        "internal_xmp": internal_xmp,
        "sidecar_xmp": sidecar_xmp,
    }


def _extract_video_tags(
    ext: str, tags: Mapping[str, object], xmp_tags: Mapping[str, object]
) -> list[tuple[str, DateSource, ParsedExifTime | None, bool]]:
    """Return ordered list of (tag_label, source, parsed, naive_is_utc) for video."""
    is_legacy = ext in VIDEO_LEGACY_EXTS
    internal_xmp = parse_exif_datetime(
        get_tag(tags, "XMP-photoshop:DateCreated", "XMP:DateCreated")
    )
    sidecar_xmp = parse_exif_datetime(
        get_tag(xmp_tags, "XMP-photoshop:DateCreated", "XMP:DateCreated")
    )
    if is_legacy:
        specs: list[tuple[str, DateSource, object, bool]] = [
            (
                "riff_dto",
                "container_tag",
                get_tag(
                    tags,
                    "RIFF:DateTimeOriginal",
                    "AVI:DateTimeOriginal",
                    "ExifIFD:DateTimeOriginal",
                    "IFD0:DateTimeOriginal",
                ),
                False,
            ),
            (
                "media_create",
                "container_tag",
                get_tag(tags, "QuickTime:MediaCreateDate", "MediaCreateDate"),
                False,
            ),
            (
                "track_create",
                "container_tag",
                get_tag(tags, "QuickTime:TrackCreateDate", "Track1:TrackCreateDate"),
                False,
            ),
        ]
        entries = [
            (lbl, src, parse_exif_datetime(raw), utc_flag) for lbl, src, raw, utc_flag in specs
        ]
        entries.append(("internal_xmp", "internal_xmp", internal_xmp, False))
        entries.append(("sidecar_xmp", "sidecar_xmp", sidecar_xmp, False))
        return entries

    # Self-contained videos (.mov, .mp4, .m4v, .3gp): naive container tags are UTC
    specs_sc: list[tuple[str, DateSource, object, bool]] = [
        ("keys_creation", "container_tag", get_tag(tags, "Keys:CreationDate"), True),
        ("qt_creation", "container_tag", get_tag(tags, "QuickTime:CreationDate"), True),
        (
            "media_create",
            "container_tag",
            get_tag(
                tags,
                "Track1:MediaCreateDate",
                "QuickTime:MediaCreateDate",
                "MediaCreateDate",
                "QuickTime:CreateDate",
            ),
            True,
        ),
        (
            "track_create",
            "container_tag",
            get_tag(tags, "Track1:TrackCreateDate", "QuickTime:TrackCreateDate", "TrackCreateDate"),
            True,
        ),
    ]
    entries_sc = [
        (lbl, src, parse_exif_datetime(raw), utc_flag) for lbl, src, raw, utc_flag in specs_sc
    ]
    entries_sc.append(("internal_xmp", "internal_xmp", internal_xmp, False))
    entries_sc.append(("sidecar_xmp", "sidecar_xmp", sidecar_xmp, False))
    return entries_sc


def _gps_utc_datetime(tags: Mapping[str, object]) -> datetime | None:
    raw_date = clean_tag_str(get_tag(tags, "GPS:GPSDateStamp", "EXIF:GPSDateStamp"))
    raw_time = clean_tag_str(get_tag(tags, "GPS:GPSTimeStamp", "EXIF:GPSTimeStamp"))
    if raw_date is None or raw_time is None:
        return None
    dm = _GPS_DATE_RE.match(raw_date)
    tm = _GPS_TIME_RE.match(raw_time)
    if not dm or not tm:
        return None
    try:
        return datetime(
            int(dm.group(1)),
            int(dm.group(2)),
            int(dm.group(3)),
            int(tm.group(1)),
            int(tm.group(2)),
            int(tm.group(3)),
            tzinfo=UTC,
        )
    except ValueError:
        return None


def _item_offset_minutes(
    cand: PipelineCandidate,
    extraction: InitialDateExtraction,
) -> int | None:
    """Compute item reported UTC offset in minutes for Stage 5 tz_drift (DEC-047)."""
    if cand.media_type == "photo":
        off_str = clean_tag_str(
            get_tag(cand.tags, "ExifIFD:OffsetTimeOriginal", "EXIF:OffsetTimeOriginal")
        )
        if off_str:
            parsed_hint = parse_exif_datetime("2020:01:01 00:00:00", offset_hint=off_str)
            if parsed_hint and parsed_hint.tz_offset is not None:
                return round(parsed_hint.tz_offset.total_seconds() / 60)
    else:
        # Video: explicit non-container offsets ONLY (Keys/QT CreationDate or XMP:DateCreated),
        # or DEC-021 video GPS timezone offset — NEVER raw MediaCreateDate/TrackCreateDate UTC!
        for src_tags in (cand.tags, cand.xmp_tags):
            for key in (
                "Keys:CreationDate",
                "QuickTime:CreationDate",
                "XMP-photoshop:DateCreated",
                "XMP:DateCreated",
            ):
                parsed = parse_exif_datetime(get_tag(src_tags, key))
                if parsed and parsed.is_valid and parsed.tz_offset is not None:
                    if key.startswith(("Keys:", "QuickTime:")) and parsed.explicit_utc:
                        continue
                    return round(parsed.tz_offset.total_seconds() / 60)
        if cand.gps_coords is not None and extraction.resolved_local is not None:
            lat, lon = cand.gps_coords
            iana = _get_timezone_finder().timezone_at(lng=lon, lat=lat)
            if iana:
                tz = parse_timezone_spec(iana)
                localized = extraction.resolved_local.replace(tzinfo=None).replace(tzinfo=tz)
                off = localized.utcoffset()
                if off is not None:
                    return round(off.total_seconds() / 60)

    # Fallback: GPSTimeStamp + GPSDateStamp (requires both!)
    gps_utc = _gps_utc_datetime(cand.tags)
    if gps_utc is not None and extraction.resolved_local is not None:
        local_naive = extraction.resolved_local.replace(tzinfo=None)
        delta_mins = round((local_naive - gps_utc.replace(tzinfo=None)).total_seconds() / 60)
        if -14 * 60 <= delta_mins <= 14 * 60:
            return delta_mins
    return None


def extract_candidate_date(
    cand: PipelineCandidate,
    *,
    batch_tz: str | None,
    now_utc: datetime | None = None,
) -> InitialDateExtraction:
    """Run Stage 5 read-only date extraction + per-item Tier 1 & Tier 2 (tag/web) analysis."""
    ref_now = now_utc or datetime.now(UTC)
    target_tzinfo, target_tz_label = resolve_target_tz(batch_tz, cand.gps_coords)
    missing_camera = cand.exif_make is None and cand.exif_model is None
    fn_dt = parse_filename_timestamp(cand.source_path.name)
    anomalies: list[str] = []

    raw_candidates_for_epoch: list[datetime] = []
    resolved_local: datetime | None = None
    date_precision: DatePrecision | None = None
    date_source: DateSource | None = None
    orig_exif_str: str | None = None
    requires_staged_write = False
    has_valid_dto_score = False
    needs_dto_create_alignment = False
    has_confirmable_capture_tag = False
    primary_internal_for_web: ParsedExifTime | None = None
    primary_xmp_for_web: ParsedExifTime | None = None
    primary_tag_utc: datetime | None = None

    if cand.media_type == "photo":
        ptags = _extract_photo_tags(cand.tags, cand.xmp_tags)
        dto = ptags["dto"]
        cdt = ptags["create_date"]
        ixmp = ptags["internal_xmp"]
        sxmp = ptags["sidecar_xmp"]

        chosen: tuple[DateSource, ParsedExifTime] | None = None
        if dto and dto.is_valid:
            chosen = ("internal_exif", dto)
        elif cdt and cdt.is_valid:
            chosen = ("internal_exif", cdt)
        elif ixmp and ixmp.is_valid:
            chosen = ("internal_xmp", ixmp)
        elif sxmp and sxmp.is_valid:
            chosen = ("sidecar_xmp", sxmp)

        zero_seen = any(t is not None and t.is_zero for t in (dto, cdt, ixmp, sxmp))
        if chosen is not None:
            src, ptime = chosen
            assert ptime.naive_dt is not None
            date_source = src
            date_precision = "exact"
            orig_exif_str = ptime.raw_str
            resolved_local = ptime.to_localized(target_tzinfo, naive_is_utc=False)
            if ptime.tz_offset is not None:
                target_tz_label = ptime.offset_str or format_tz_offset(resolved_local)
            raw_candidates_for_epoch.append(ptime.naive_dt)
            has_confirmable_capture_tag = bool(dto and dto.is_valid)

            if cand.format_ext in RAW_EXTS:
                # RAW never invokes exiftool on binary; only staged-write if sidecar needs update
                if src == "sidecar_xmp":
                    requires_staged_write = True
                elif cand.xmp_source_path is not None:
                    sxmp_valid = (
                        sxmp is not None and sxmp.is_valid and sxmp.naive_dt == ptime.naive_dt
                    )
                    requires_staged_write = not sxmp_valid
            elif src in {"internal_xmp", "sidecar_xmp"}:
                requires_staged_write = True

            # |DTO - CreateDate| > 24h (ignore zeroed secondary CreateDate!)
            if dto and dto.is_valid and cdt and cdt.is_valid:
                assert dto.naive_dt is not None and cdt.naive_dt is not None
                if abs((dto.naive_dt - cdt.naive_dt).total_seconds()) > 86400.0:
                    if "tag_discrepancy" not in anomalies:
                        anomalies.append("tag_discrepancy")
                    needs_dto_create_alignment = True

            # |resolved - filename| > 24h
            if (
                fn_dt is not None
                and abs((resolved_local.replace(tzinfo=None) - fn_dt).total_seconds()) > 86400.0
                and "tag_discrepancy" not in anomalies
            ):
                anomalies.append("tag_discrepancy")

            # web_export_chaos (Make & Model both absent)
            primary_internal_for_web = (
                dto if (dto and dto.is_valid) else (cdt if (cdt and cdt.is_valid) else None)
            )
            primary_xmp_for_web = ixmp if (ixmp and ixmp.is_valid) else None
            if missing_camera:
                if primary_internal_for_web and primary_xmp_for_web:
                    assert (
                        primary_internal_for_web.naive_dt is not None
                        and primary_xmp_for_web.naive_dt is not None
                    )
                    if (
                        abs(
                            (
                                primary_internal_for_web.naive_dt - primary_xmp_for_web.naive_dt
                            ).total_seconds()
                        )
                        > 60.0
                    ):
                        anomalies.append("web_export_chaos")
                base_for_fn = primary_internal_for_web or primary_xmp_for_web
                if (
                    base_for_fn is not None
                    and base_for_fn.naive_dt is not None
                    and fn_dt is not None
                    and abs((base_for_fn.naive_dt - fn_dt).total_seconds()) > 60.0
                    and "web_export_chaos" not in anomalies
                ):
                    anomalies.append("web_export_chaos")

        elif fn_dt is not None and not zero_seen:
            date_source = "filename_parsed"
            date_precision = "filename_parsed"
            resolved_local = fn_dt.replace(tzinfo=target_tzinfo)
            requires_staged_write = True
        else:
            if zero_seen:
                anomalies.append("zero_date")
            else:
                anomalies.append("missing_date")
            if fn_dt is not None:
                resolved_local = fn_dt.replace(tzinfo=target_tzinfo)

        # EXIF score DTO validity check
        if dto and dto.is_valid and dto.naive_dt is not None:
            dto_local = dto.to_localized(target_tzinfo, naive_is_utc=False)
            if (
                not _is_epoch_reset_dt(dto.naive_dt, missing_camera=missing_camera)
                and not _is_epoch_reset_dt(dto_local, missing_camera=missing_camera)
                and dto_local.astimezone(UTC) <= ref_now + timedelta(hours=24)
                and dto_local.year >= 1995
            ):
                has_valid_dto_score = True

    else:
        # Video path (self-contained vs legacy .avi/.mpg/.mpeg)
        is_legacy = cand.format_ext in VIDEO_LEGACY_EXTS
        ventries = _extract_video_tags(cand.format_ext, cand.tags, cand.xmp_tags)

        valid_entries: list[tuple[str, DateSource, ParsedExifTime, bool]] = []
        zero_seen = False
        for lbl, src, v_ptime, naive_is_utc in ventries:
            if v_ptime is None:
                continue
            if v_ptime.is_zero:
                zero_seen = True
                continue
            if v_ptime.is_valid:
                valid_entries.append((lbl, src, v_ptime, naive_is_utc))

        # Ignore uninitialized secondary 1904-01-01 00:00:00 when higher-priority valid tag exists
        primary_non_epoch = [
            e
            for e in valid_entries
            if e[2].naive_dt is not None
            and not (
                e[0] in {"media_create", "track_create"}
                and e[2].naive_dt == datetime(1904, 1, 1, 0, 0, 0)
            )
        ]
        effective_entries = primary_non_epoch if primary_non_epoch else valid_entries

        container_valid = [e for e in effective_entries if e[1] == "container_tag"]
        has_confirmable_capture_tag = bool(container_valid)

        if effective_entries:
            lbl, src, ptime, naive_is_utc = effective_entries[0]
            assert ptime.naive_dt is not None
            date_source = src
            date_precision = "exact"
            orig_exif_str = ptime.raw_str
            resolved_local = ptime.to_localized(
                target_tzinfo, naive_is_utc=naive_is_utc, convert_explicit_utc=True
            )
            if ptime.tz_offset is not None and not ptime.explicit_utc:
                target_tz_label = ptime.offset_str or format_tz_offset(resolved_local)
            primary_tag_utc = ptime.to_utc(target_tzinfo, naive_is_utc=naive_is_utc)
            raw_candidates_for_epoch.append(ptime.naive_dt)

            if is_legacy:
                # DEC-048: Direct Move ONLY when container_tag AND incoming .xmp already carries
                # valid explicit offset matching resolved_local within 1s
                sxmp = next((e[2] for e in valid_entries if e[0] == "sidecar_xmp"), None)
                if (
                    src == "container_tag"
                    and sxmp is not None
                    and sxmp.tz_offset is not None
                    and sxmp.naive_dt is not None
                    and resolved_local.utcoffset() == sxmp.tz_offset
                    and abs((sxmp.to_utc(target_tzinfo) - primary_tag_utc).total_seconds()) <= 1.0
                ):
                    requires_staged_write = False
                else:
                    requires_staged_write = True
            else:
                if (
                    src == "container_tag"
                    and ptime.tz_offset is not None
                    and not ptime.explicit_utc
                ):
                    requires_staged_write = False
                else:
                    requires_staged_write = True

            # Max pairwise UTC spread > 24h across valid container tags
            container_utcs = [
                e[2].to_utc(target_tzinfo, naive_is_utc=e[3]) for e in container_valid
            ]
            if len(container_utcs) >= 2:
                spread = (max(container_utcs) - min(container_utcs)).total_seconds()
                if spread > 86400.0:
                    anomalies.append("tag_discrepancy")

            # Localized primary vs filename > 24h
            if (
                fn_dt is not None
                and abs((resolved_local.replace(tzinfo=None) - fn_dt).total_seconds()) > 86400.0
                and "tag_discrepancy" not in anomalies
            ):
                anomalies.append("tag_discrepancy")

            # web_export_chaos on videos (Make & Model both absent)
            if missing_camera:
                xmp_cmp = next(
                    (
                        e[2]
                        for e in effective_entries
                        if (e[0] == "internal_xmp") or (is_legacy and e[0] == "sidecar_xmp")
                    ),
                    None,
                )
                primary_c_utc = (
                    container_valid[0][2].to_utc(target_tzinfo, naive_is_utc=container_valid[0][3])
                    if container_valid
                    else None
                )
                if primary_c_utc is not None and xmp_cmp is not None:
                    # Naive video XMP preserves local wall-clock in target_tz per DEC-043
                    xmp_utc = xmp_cmp.to_utc(target_tzinfo, naive_is_utc=False)
                    if abs((primary_c_utc - xmp_utc).total_seconds()) > 60.0:
                        anomalies.append("web_export_chaos")
                if (
                    fn_dt is not None
                    and abs((resolved_local.replace(tzinfo=None) - fn_dt).total_seconds()) > 60.0
                    and "web_export_chaos" not in anomalies
                ):
                    anomalies.append("web_export_chaos")

            if (
                not _is_epoch_reset_dt(ptime.naive_dt, missing_camera=missing_camera)
                and not _is_epoch_reset_dt(resolved_local, missing_camera=missing_camera)
                and primary_tag_utc <= ref_now + timedelta(hours=24)
                and resolved_local.year >= 1995
            ):
                has_valid_dto_score = True
        elif fn_dt is not None and not zero_seen:
            date_source = "filename_parsed"
            date_precision = "filename_parsed"
            resolved_local = fn_dt.replace(tzinfo=target_tzinfo)
            requires_staged_write = True
        else:
            if zero_seen:
                anomalies.append("zero_date")
            else:
                anomalies.append("missing_date")
            if fn_dt is not None:
                resolved_local = fn_dt.replace(tzinfo=target_tzinfo)

    # Evaluate shared Tier 1 checks: epoch_reset, future_date, pre_1995
    has_1970_or_1904_epoch = False
    if "missing_date" not in anomalies and "zero_date" not in anomalies:
        has_1970_or_1904_epoch = any(
            _is_epoch_1970_or_1904(dt) for dt in raw_candidates_for_epoch
        ) or (resolved_local is not None and _is_epoch_1970_or_1904(resolved_local))
        epoch_flagged = any(
            _is_epoch_reset_dt(dt, missing_camera=missing_camera) for dt in raw_candidates_for_epoch
        )
        if not epoch_flagged and resolved_local is not None:
            epoch_flagged = _is_epoch_reset_dt(resolved_local, missing_camera=missing_camera)
        if epoch_flagged:
            anomalies.append("epoch_reset")

        if resolved_local is not None:
            if resolved_local.astimezone(UTC) > ref_now + timedelta(hours=24):
                anomalies.append("future_date")
            if resolved_local.year < 1995:
                anomalies.append("pre_1995")

    return InitialDateExtraction(
        resolved_local=resolved_local,
        date_precision=date_precision,
        date_source=date_source,
        original_exif_date=orig_exif_str,
        target_tz=target_tz_label,
        requires_staged_write=requires_staged_write,
        has_valid_dto_for_exif_score=has_valid_dto_score,
        primary_internal_for_web=primary_internal_for_web,
        primary_xmp_for_web=primary_xmp_for_web,
        primary_tag_utc=primary_tag_utc,
        filename_dt=fn_dt,
        anomaly_reasons=anomalies,
        needs_dto_create_alignment=needs_dto_create_alignment,
        has_confirmable_capture_tag=has_confirmable_capture_tag,
        has_1970_or_1904_epoch=has_1970_or_1904_epoch,
        raw_explicit_offset_minutes=None,
    )


def _haversine_meters(p1: tuple[float, float], p2: tuple[float, float]) -> float:
    lat1, lon1 = math.radians(p1[0]), math.radians(p1[1])
    lat2, lon2 = math.radians(p2[0]), math.radians(p2[1])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2.0) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2.0) ** 2
    return 2.0 * 6_371_000.0 * math.asin(math.sqrt(min(1.0, max(0.0, a))))


def _device_identity(cand: PipelineCandidate) -> tuple[str, str, str] | None:
    if not cand.exif_make and not cand.exif_model:
        return None
    return (
        (cand.exif_make or "").strip().casefold(),
        (cand.exif_model or "").strip().casefold(),
        (cand.serial_number or "").strip().casefold(),
    )


def _median_datetime(sorted_dts: list[datetime]) -> datetime:
    n = len(sorted_dts)
    mid = n // 2
    if n % 2 == 1:
        return sorted_dts[mid]
    half = (sorted_dts[mid] - sorted_dts[mid - 1]) / 2
    return sorted_dts[mid - 1] + half


def run_stage5_dates(
    candidates: list[PipelineCandidate],
    *,
    batch_tz: str | None,
    evaluate_contextual_anomalies: bool = True,
    now_utc: datetime | None = None,
) -> dict[str, InitialDateExtraction]:
    """Run Stage 5 date resolution & Tier 1/Tier 2 anomaly detection across surviving batch."""
    ref_now = now_utc or datetime.now(UTC)
    extractions: dict[str, InitialDateExtraction] = {}

    for cand in candidates:
        ext = extract_candidate_date(cand, batch_tz=batch_tz, now_utc=ref_now)
        # Preserve DEC-045 inherited RAW timestamp already applied in Stage 4
        if (
            cand.date_source == "inherited_raw"
            and cand.resolved_timestamp is not None
            and cand.date_precision is not None
        ):
            inherited_dt = datetime.fromisoformat(cand.resolved_timestamp)
            tier1_check: list[str] = []
            missing_cam = cand.exif_make is None and cand.exif_model is None
            if _is_epoch_reset_dt(inherited_dt, missing_camera=missing_cam):
                tier1_check.append("epoch_reset")
            if inherited_dt.astimezone(UTC) > ref_now + timedelta(hours=24):
                tier1_check.append("future_date")
            if inherited_dt.year < 1995:
                tier1_check.append("pre_1995")
            cand.anomaly_reasons = list(tier1_check)
            ext = InitialDateExtraction(
                resolved_local=inherited_dt,
                date_precision=cand.date_precision,
                date_source="inherited_raw",
                original_exif_date=cand.original_exif_date,
                target_tz=cand.target_tz or ext.target_tz,
                requires_staged_write=True,
                has_valid_dto_for_exif_score=False,
                primary_internal_for_web=ext.primary_internal_for_web,
                primary_xmp_for_web=ext.primary_xmp_for_web,
                primary_tag_utc=ext.primary_tag_utc,
                filename_dt=ext.filename_dt,
                anomaly_reasons=tier1_check,
                needs_dto_create_alignment=False,
                has_confirmable_capture_tag=False,
                has_1970_or_1904_epoch=False,
                raw_explicit_offset_minutes=None,
            )
        else:
            cand.original_exif_date = ext.original_exif_date
            cand.date_precision = ext.date_precision
            cand.date_source = ext.date_source
            cand.target_tz = ext.target_tz
            cand.requires_staged_write = ext.requires_staged_write
            cand.anomaly_reasons = list(ext.anomaly_reasons)
            if ext.resolved_local is not None:
                cand.resolved_timestamp = ext.resolved_local.isoformat()
        extractions[cand.item_id] = ext

    if not evaluate_contextual_anomalies:
        return extractions

    by_dir: dict[str, list[tuple[PipelineCandidate, datetime]]] = defaultdict(list)
    for cand in candidates:
        ext = extractions[cand.item_id]
        if any(r in TIER1_ANOMALIES for r in cand.anomaly_reasons):
            continue
        if ext.resolved_local is None:
            continue
        by_dir[normalize_nfc_casefold(cand.original_inbox_folder)].append(
            (cand, ext.resolved_local.astimezone(UTC))
        )

    for items in by_dir.values():
        items.sort(key=lambda pair: (pair[1], normalize_nfc_casefold(str(pair[0].source_path))))
        _apply_batch_outlier(items)
        _apply_tz_drift(items, extractions)

    return extractions


def _apply_batch_outlier(items: list[tuple[PipelineCandidate, datetime]]) -> None:
    n = len(items)
    if n < 5:
        return

    best_count = 0
    best_median: datetime | None = None
    j = 0
    for i in range(n):
        while j < n and items[j][1] - items[i][1] <= timedelta(days=14):
            j += 1
        win_len = j - i
        mid = i + win_len // 2
        if win_len % 2 == 1:
            win_median = items[mid][1]
        else:
            win_median = items[mid - 1][1] + (items[mid][1] - items[mid - 1][1]) / 2
        if win_len > best_count or (
            win_len == best_count and best_median is not None and win_median > best_median
        ):
            best_count = win_len
            best_median = win_median

    if best_median is None or best_count * 5 < 4 * n:
        return

    by_device: dict[tuple[str, str, str], list[tuple[PipelineCandidate, datetime]]] = defaultdict(
        list
    )
    for cand, ts in items:
        dev = _device_identity(cand)
        if dev is None:
            if (
                abs(ts - best_median) > timedelta(days=30)
                and "batch_outlier" not in cand.anomaly_reasons
            ):
                cand.anomaly_reasons.append("batch_outlier")
        else:
            by_device[dev].append((cand, ts))

    for dev_items in by_device.values():
        dev_median = _median_datetime([ts for _, ts in dev_items])
        if abs(dev_median - best_median) > timedelta(days=30):
            for cand, _ in dev_items:
                if "batch_outlier" not in cand.anomaly_reasons:
                    cand.anomaly_reasons.append("batch_outlier")


def _apply_tz_drift(
    items: list[tuple[PipelineCandidate, datetime]],
    extractions: Mapping[str, InitialDateExtraction],
) -> None:
    if len(items) < 2:
        return

    # Partition into contiguous <= 48h sub-windows
    sub_windows: list[list[tuple[PipelineCandidate, datetime]]] = [[items[0]]]
    for pair in items[1:]:
        if pair[1] - sub_windows[-1][-1][1] <= timedelta(hours=48):
            sub_windows[-1].append(pair)
        else:
            sub_windows.append([pair])

    for win in sub_windows:
        if len(win) < 2:
            continue
        gps_items = [pair for pair in win if pair[0].gps_coords is not None]
        no_gps_items = [pair for pair in win if pair[0].gps_coords is None]

        clusters: list[list[tuple[PipelineCandidate, datetime]]] = []
        if gps_items:
            visited: set[int] = set()
            for idx in range(len(gps_items)):
                if idx in visited:
                    continue
                cluster: list[tuple[PipelineCandidate, datetime]] = []
                stack = [idx]
                visited.add(idx)
                while stack:
                    cur = stack.pop()
                    cluster.append(gps_items[cur])
                    c_gps = gps_items[cur][0].gps_coords
                    assert c_gps is not None
                    for nxt in range(len(gps_items)):
                        if nxt in visited:
                            continue
                        n_gps = gps_items[nxt][0].gps_coords
                        assert n_gps is not None
                        if _haversine_meters(c_gps, n_gps) <= 500.0:
                            visited.add(nxt)
                            stack.append(nxt)
                clusters.append(cluster)

        if not clusters:
            groups = [win]
        elif len(clusters) == 1:
            groups = [clusters[0] + no_gps_items]
        else:
            # Ambiguous no-GPS items skip comparison when >=2 distinct spatial clusters exist
            groups = clusters

        for group in groups:
            _evaluate_tz_drift_group(group, extractions)


def _evaluate_tz_drift_group(
    group: list[tuple[PipelineCandidate, datetime]],
    extractions: Mapping[str, InitialDateExtraction],
) -> None:
    offsets: dict[str, int] = {}
    device_offsets: dict[tuple[str, str, str], list[int]] = defaultdict(list)

    for cand, _ in group:
        off = _item_offset_minutes(cand, extractions[cand.item_id])
        if off is None:
            continue
        offsets[cand.item_id] = off
        dev = _device_identity(cand)
        if dev is not None:
            device_offsets[dev].append(off)

    device_votes: Counter[int] = Counter()
    total_named_votes = 0
    for dev_offs in device_offsets.values():
        counts = Counter(dev_offs)
        top_off, top_cnt = counts.most_common(1)[0]
        if top_cnt * 2 > len(dev_offs):
            device_votes[top_off] += 1
            total_named_votes += 1

    if total_named_votes == 0:
        return
    maj_off, maj_cnt = device_votes.most_common(1)[0]
    if maj_cnt * 2 <= total_named_votes:
        return

    for cand, _ in group:
        if cand.item_id not in offsets:
            continue
        diff_mins = abs(offsets[cand.item_id] - maj_off)
        nearest_hour = round(diff_mins / 60)
        if (
            1 <= nearest_hour <= 26
            and abs(diff_mins - nearest_hour * 60) <= 5
            and "tz_drift" not in cand.anomaly_reasons
        ):
            cand.anomaly_reasons.append("tz_drift")


def _parse_clock_shift_delta(spec: str) -> timedelta:
    cleaned = spec.strip()
    if not cleaned:
        raise PolicyError("Empty --clock-shift delta.")
    hms = _CLOCK_SHIFT_HMS_RE.match(cleaned)
    if hms:
        sign = -1 if hms.group("sign") == "-" else 1
        try:
            delta = timedelta(
                hours=int(hms.group("h")),
                minutes=int(hms.group("m")),
                seconds=int(hms.group("s") or "0"),
            )
            return delta * sign
        except OverflowError as exc:
            raise PolicyError(f"--clock-shift delta out of range: {spec!r}") from exc

    sign = 1
    body = cleaned
    if body[0] in {"+", "-"}:
        sign = -1 if body[0] == "-" else 1
        body = body[1:].strip()

    pos = 0
    total = timedelta()
    matched_any = False
    try:
        for m in _CLOCK_SHIFT_TOKEN_RE.finditer(body):
            gap = body[pos : m.start()].strip()
            if gap:
                raise PolicyError(f"Invalid --clock-shift delta syntax: {spec!r}")
            matched_any = True
            val = int(m.group(1))
            unit = m.group(2).lower()
            if unit == "d":
                total += timedelta(days=val)
            elif unit == "h":
                total += timedelta(hours=val)
            elif unit == "m":
                total += timedelta(minutes=val)
            else:
                total += timedelta(seconds=val)
            pos = m.end()
        if not matched_any or body[pos:].strip():
            raise PolicyError(f"Invalid --clock-shift delta syntax: {spec!r}")
        return total * sign
    except OverflowError as exc:
        raise PolicyError(f"--clock-shift delta out of range: {spec!r}") from exc


def _validate_resolved_datetime(
    dt: datetime, *, confirm_pre_1995: bool, ref_now: datetime, action_label: str
) -> None:
    if _is_epoch_1970_or_1904(dt):
        raise PolicyError(f"{action_label}: rejected forbidden 1970/1904 epoch date ({dt.date()}).")
    if dt.astimezone(UTC) > ref_now + timedelta(hours=24):
        raise PolicyError(f"{action_label}: rejected future date ({dt.isoformat()}).")
    if dt.year < 1995 and not confirm_pre_1995:
        raise PolicyError(
            f"{action_label}: date {dt.date()} is before 1995; pass --confirm-pre-1995 to confirm."
        )


def validate_needs_date_resolution_args(resolution: NeedsDateResolution) -> None:
    """Fail fast on invalid NeedsDateResolution action/value combinations."""
    action = resolution.action
    value = (resolution.value or "").strip()
    if action in {"assign_date", "assign_approx", "clock_shift", "tz_retag"} and not value:
        raise PolicyError(f"Action {action} requires a non-empty value.")
    if action in {"use_mtime", "confirm_existing"} and value:
        raise PolicyError(f"Action {action} does not accept a value argument.")


def resolve_needs_date_candidates(
    candidates: list[PipelineCandidate],
    extractions: Mapping[str, InitialDateExtraction],
    resolution: NeedsDateResolution,
    *,
    batch_tz: str | None,
    now_utc: datetime | None = None,
) -> None:
    """Validate and apply NeedsDateResolution onto selected NeedsDateBatch candidates."""
    ref_now = now_utc or datetime.now(UTC)
    action = resolution.action
    value = (resolution.value or "").strip()

    validate_needs_date_resolution_args(resolution)

    if action == "use_mtime":
        for cand in candidates:
            try:
                st = cand.current_path.lstat()
            except OSError as exc:
                raise PolicyError(
                    f"use_mtime: failed to inspect mtime for {cand.current_path.name}: {exc}"
                ) from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise PolicyError(
                    f"use_mtime: refused symlink or non-regular file {cand.current_path.name}."
                )
            if st.st_mtime == 0:
                raise PolicyError(
                    f"use_mtime: rejected forbidden 0/1970 epoch mtime on {cand.current_path.name}."
                )
            try:
                raw_utc_dt = datetime.fromtimestamp(st.st_mtime, tz=UTC)
            except (OverflowError, OSError, ValueError) as exc:
                raise PolicyError(
                    f"use_mtime: out-of-range mtime on {cand.current_path.name}: {exc}"
                ) from exc
            if _is_epoch_1970_or_1904(raw_utc_dt):
                raise PolicyError(
                    f"use_mtime: rejected forbidden 1970/1904 epoch mtime ({raw_utc_dt.date()})."
                )
            tz_info, tz_label = resolve_target_tz(batch_tz, cand.gps_coords)
            localized = raw_utc_dt.replace(microsecond=0).astimezone(tz_info)
            _validate_resolved_datetime(
                localized,
                confirm_pre_1995=resolution.confirm_pre_1995,
                ref_now=ref_now,
                action_label="use_mtime",
            )
            cand.resolved_timestamp = localized.isoformat()
            cand.target_tz = tz_label
            cand.date_precision = "exact"
            cand.date_source = "manual_mtime"
            cand.approx_bucket = None
            cand.pre_1995_confirmed = resolution.confirm_pre_1995
            cand.anomaly_reasons = []
            cand.requires_staged_write = True
        return

    if action == "assign_date":
        parsed = parse_exif_datetime(value)
        if parsed is None or parsed.is_zero or not parsed.is_valid or parsed.naive_dt is None:
            raise PolicyError(f"Invalid --assign-date timestamp: {value!r}")
        for cand in candidates:
            tz_info, tz_label = resolve_target_tz(batch_tz, cand.gps_coords)
            dt = parsed.to_localized(tz_info, naive_is_utc=False)
            if parsed.tz_offset is not None:
                tz_label = parsed.offset_str or format_tz_offset(dt)
            _validate_resolved_datetime(
                dt,
                confirm_pre_1995=resolution.confirm_pre_1995,
                ref_now=ref_now,
                action_label="assign_date",
            )
            cand.resolved_timestamp = dt.isoformat()
            cand.target_tz = tz_label
            cand.date_precision = "exact"
            cand.date_source = "manual_exact"
            cand.approx_bucket = None
            cand.pre_1995_confirmed = resolution.confirm_pre_1995
            cand.anomaly_reasons = []
            cand.requires_staged_write = True
        return

    if action == "assign_approx":
        day_m = _APPROX_DAY_RE.match(value)
        month_m = _APPROX_MONTH_RE.match(value)
        year_m = _APPROX_YEAR_RE.match(value)
        if day_m:
            try:
                base_date = date(int(day_m.group(1)), int(day_m.group(2)), int(day_m.group(3)))
            except ValueError as exc:
                raise PolicyError(f"Invalid --assign-approx date: {value!r}") from exc
            precision: DatePrecision = "day_approx"
            probe_dt = datetime(base_date.year, base_date.month, base_date.day, 13, 0, 0)
            bucket = "m1_default"
        elif month_m:
            try:
                base_date = date(int(month_m.group(1)), int(month_m.group(2)), 1)
            except ValueError as exc:
                raise PolicyError(f"Invalid --assign-approx month: {value!r}") from exc
            precision = "month_approx"
            probe_dt = datetime(base_date.year, base_date.month, 1, 9, 0, 0)
            bucket = None
        elif year_m:
            yr = int(year_m.group(1))
            if yr < 1800 or yr > 9999:
                raise PolicyError(f"Invalid --assign-approx year: {value!r}")
            precision = "year_approx"
            probe_dt = datetime(yr, 1, 1, 9, 0, 0)
            bucket = None
        else:
            raise PolicyError(
                f"Invalid --assign-approx format {value!r}; expected YYYY-MM-DD, YYYY-MM, or YYYY."
            )

        for cand in candidates:
            tz_info, tz_label = resolve_target_tz(batch_tz, cand.gps_coords)
            dt = probe_dt.replace(tzinfo=tz_info)
            _validate_resolved_datetime(
                dt,
                confirm_pre_1995=resolution.confirm_pre_1995,
                ref_now=ref_now,
                action_label="assign_approx",
            )
            cand.resolved_timestamp = dt.isoformat()
            cand.target_tz = tz_label
            cand.date_precision = precision
            cand.date_source = "manual_approx"
            cand.approx_bucket = cast("ApproxBucket | None", bucket)
            cand.pre_1995_confirmed = resolution.confirm_pre_1995
            cand.anomaly_reasons = []
            cand.requires_staged_write = True
        return

    if action == "clock_shift":
        delta = _parse_clock_shift_delta(value)
        for cand in candidates:
            if "missing_date" in cand.anomaly_reasons or "zero_date" in cand.anomaly_reasons:
                raise PolicyError(
                    f"clock_shift forbidden on {cand.current_path.name} with missing/zero date."
                )
            ext = extractions[cand.item_id]
            base_dt = ext.resolved_local
            if base_dt is None and cand.resolved_timestamp:
                base_dt = datetime.fromisoformat(cand.resolved_timestamp)
            if base_dt is None:
                raise PolicyError(f"No timestamp available for clock_shift on {cand.item_id}.")
            if batch_tz is not None:
                tz_info, tz_label = resolve_target_tz(batch_tz, cand.gps_coords)
                shifted = (base_dt + delta).astimezone(tz_info)
            else:
                shifted = base_dt + delta
                tz_label = cand.target_tz or format_tz_offset(shifted)
            _validate_resolved_datetime(
                shifted,
                confirm_pre_1995=resolution.confirm_pre_1995,
                ref_now=ref_now,
                action_label="clock_shift",
            )
            cand.resolved_timestamp = shifted.isoformat()
            cand.target_tz = tz_label
            cand.date_precision = "shifted_clock"
            cand.date_source = "manual_shift"
            cand.approx_bucket = None
            cand.pre_1995_confirmed = resolution.confirm_pre_1995
            cand.anomaly_reasons = []
            cand.requires_staged_write = True
        return

    if action == "tz_retag":
        try:
            new_tz = parse_timezone_spec(value)
        except ValueError as exc:
            raise PolicyError(f"Invalid --tz-retag timezone: {value!r}") from exc
        for cand in candidates:
            if "missing_date" in cand.anomaly_reasons or "zero_date" in cand.anomaly_reasons:
                raise PolicyError(
                    f"tz_retag forbidden on {cand.current_path.name} with missing/zero date."
                )
            ext = extractions[cand.item_id]
            base_dt = ext.resolved_local
            if base_dt is None and cand.resolved_timestamp:
                base_dt = datetime.fromisoformat(cand.resolved_timestamp)
            if base_dt is None:
                raise PolicyError(f"No timestamp available for tz_retag on {cand.item_id}.")
            # DEC-052: preserve local wall-clock time unchanged, attach new_tz
            retagged = base_dt.replace(tzinfo=None).replace(tzinfo=new_tz)
            _validate_resolved_datetime(
                retagged,
                confirm_pre_1995=resolution.confirm_pre_1995,
                ref_now=ref_now,
                action_label="tz_retag",
            )
            cand.resolved_timestamp = retagged.isoformat()
            cand.target_tz = value
            cand.date_precision = "shifted_clock"
            cand.date_source = "manual_tz"
            cand.approx_bucket = None
            cand.pre_1995_confirmed = resolution.confirm_pre_1995
            cand.anomaly_reasons = []
            cand.requires_staged_write = True
        return

    # confirm_existing (DEC-039, domain_rules §4.3.4)
    for cand in candidates:
        reasons = set(cand.anomaly_reasons)
        ext = extractions[cand.item_id]
        if reasons & {"missing_date", "zero_date", "future_date"}:
            raise PolicyError(
                f"confirm_existing forbidden on {cand.current_path.name} ({sorted(reasons)})."
            )
        if "pre_1995" in reasons and not resolution.confirm_pre_1995:
            raise PolicyError(
                f"confirm_existing on {cand.current_path.name} requires --confirm-pre-1995."
            )
        if "epoch_reset" in reasons and ext.has_1970_or_1904_epoch:
            raise PolicyError(
                f"confirm_existing forbidden on 1970/1904 epoch_reset ({cand.current_path.name})."
            )
        if "web_export_chaos" in reasons and not ext.has_confirmable_capture_tag:
            raise PolicyError(
                "confirm_existing on web_export_chaos requires valid EXIF/container tag "
                f"({cand.current_path.name})."
            )
        if cand.resolved_timestamp is None:
            raise PolicyError(f"confirm_existing has no resolved timestamp for {cand.item_id}.")

        # Gate (a): anomalies requiring tag alignment
        is_raw = cand.format_ext in RAW_EXTS
        needs_alignment = False
        if "web_export_chaos" in reasons:
            needs_alignment = (not is_raw) or (cand.xmp_source_path is not None)
        if "tag_discrepancy" in reasons:
            if cand.media_type == "video":
                needs_alignment = (not is_raw) and (
                    cand.format_ext in VIDEO_EXTS
                    and (
                        cand.format_ext in VIDEO_SELF_CONTAINED_EXTS
                        or cand.xmp_source_path is not None
                    )
                )
                if cand.format_ext in VIDEO_LEGACY_EXTS:
                    needs_alignment = True
            elif is_raw:
                needs_alignment = cand.xmp_source_path is not None
            elif ext.needs_dto_create_alignment:
                needs_alignment = True

        # Gate (b): deferred write required (inherited_raw / filename_parsed / XMP)
        source_needs_write = cand.date_source in {
            "inherited_raw",
            "filename_parsed",
            "internal_xmp",
            "sidecar_xmp",
        }
        cand.requires_staged_write = (
            needs_alignment or ext.requires_staged_write or source_needs_write
        )
        cand.pre_1995_confirmed = resolution.confirm_pre_1995
        if cand.date_precision is None:
            cand.date_precision = (
                "filename_parsed" if cand.date_source == "filename_parsed" else "exact"
            )
        cand.anomaly_reasons = []


if TYPE_CHECKING:
    from photo_library_agent.contracts import ApproxBucket
