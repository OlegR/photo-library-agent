"""Typed Pydantic v2 DTO contracts and domain constants."""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

_ANSI_ESC_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|.)")


def normalize_nfc(value: str) -> str:
    """Normalize string to Unicode NFC (APFS NFD/NFC parity)."""
    return unicodedata.normalize("NFC", value)


def normalize_nfc_casefold(value: str) -> str:
    """Normalize string to Unicode NFC + casefold for case-insensitive path comparisons."""
    return unicodedata.normalize("NFC", value).casefold()


def sanitize_untrusted_text(value: str, *, max_len: int = 80) -> str:
    """Strip C0/C1/bidi control characters, normalize whitespace, and bound length."""
    if not value:
        return ""
    nfc = unicodedata.normalize("NFC", value)
    cleaned = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in nfc)
    collapsed = " ".join(cleaned.split())
    return collapsed[:max_len]


def sanitize_terminal_text(
    value: object,
    *,
    multiline: bool = False,
    max_len: int = 512,
) -> str:
    """Strip ANSI CSI/OSC sequences and C0/C1/bidi controls for safe terminal rendering."""
    no_ansi = _ANSI_ESC_RE.sub("", str(value))
    if not multiline:
        return sanitize_untrusted_text(no_ansi, max_len=max_len)
    nfc = unicodedata.normalize("NFC", no_ansi)
    cleaned = "".join(
        ch if ch in ("\n", "\t") or not unicodedata.category(ch).startswith("C") else " "
        for ch in nfc
    )
    return cleaned[:max_len]


def safe_json_dumps(data: Any) -> str:
    """Serialize JSON escaping angle brackets so metadata cannot break XML/chat fences."""
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


def is_os_junk(filename: str) -> bool:
    """Return True strictly for authorized OS metadata junk (DEC-044)."""
    return filename in {".DS_Store", "Thumbs.db"} or filename.startswith("._")


MediaType = Literal["photo", "video"]
DatePrecision = Literal[
    "exact",
    "filename_parsed",
    "shifted_clock",
    "day_approx",
    "month_approx",
    "year_approx",
    "legacy_unparsed",
]
DateSource = Literal[
    "internal_exif",
    "container_tag",
    "internal_xmp",
    "sidecar_xmp",
    "filename_parsed",
    "inherited_raw",
    "manual_exact",
    "manual_mtime",
    "manual_shift",
    "manual_tz",
    "manual_approx",
    "archive_path",
]
ApproxBucket = Literal[
    "m1_default",
    "morning",
    "midday",
    "sunset",
    "evening",
    "night",
]
PlanMode = Literal["INBOX", "NEEDS_DATE_REENTRY"]
PlanStatus = Literal["PENDING", "EXECUTING", "CONSUMED", "EXPIRED", "ABORTED"]
ItemType = Literal["MEDIA", "STANDALONE_XMP"]
ExecutionState = Literal[
    "PLANNED",
    "PRE_HASH_SAVED",
    "STAGED_METADATA_WRITTEN",
    "ARCHIVED",
    "QUARANTINED",
    "NEEDS_DATE",
]
PlannedActionType = Literal["ARCHIVE", "QUARANTINE", "NEEDS_DATE"]
ReviewBucket = Literal[
    "duplicates",
    "variants",
    "bursts",
    "low_quality",
    "screenshots",
    "corrupted",
    "unsupported",
]
ExecutionStatus = Literal[
    "SUCCEEDED",
    "PARTIAL_ERROR_ISOLATED",
    "ABORTED_CONFLICT",
    "ABORTED_VOLUME_IO",
    "ABORTED_STALE",
]
NeedsDateActionType = Literal[
    "assign_date",
    "assign_approx",
    "use_mtime",
    "clock_shift",
    "tz_retag",
    "confirm_existing",
]
PreferenceKey = Literal[
    "blur_laplacian_threshold",
    "exposure_clip_ratio",
    "variant_similarity_threshold",
    "burst_similarity_threshold",
]
PreferenceUpdatedBy = Literal["default", "cli", "agent_confirmed"]


class IndexStats(BaseModel):
    """Result summary for read-only archive indexing."""

    model_config = ConfigDict(frozen=True)

    total_files: int
    new_indexed: int
    skipped_unchanged: int
    pruned_deleted: int
    corrupt_logged: int
    duration_sec: float
    index_version: int


class ScopedFileSnapshot(BaseModel):
    """Immutable snapshot of a single file covered by DryRunPlan.source_scope."""

    model_config = ConfigDict(frozen=True)

    path: str
    normalized_key: str
    size: int
    mtime_ns: int
    scope_root: Literal["inbox", "needs_date"] = "inbox"


class PlannedAction(BaseModel):
    """Single planned file/sidecar operation inside DryRunPlan."""

    model_config = ConfigDict(frozen=True)

    item_id: str
    item_type: ItemType
    source_path: str
    current_path: str
    target_path: str
    xmp_source_path: str | None = None
    xmp_target_path: str | None = None
    planned_action: PlannedActionType
    review_bucket: ReviewBucket | None = None
    needs_date_batch_id: str | None = None
    original_inbox_folder: str | None = None
    anomaly_reasons: list[str] = Field(default_factory=list)
    pre_1995_confirmed: bool = False
    richer_exif_for_phase2: bool = False
    original_sha256: str
    original_xmp_sha256: str | None = None
    file_size: int = 0
    pixel_hash: str | None = None
    perceptual_hash: int | None = None
    width: int | None = None
    height: int | None = None
    exif_make: str | None = None
    exif_model: str | None = None
    exif_completeness_score: int = 0
    content_identifier: str | None = None
    original_exif_date: str | None = None
    date_precision: DatePrecision | None = None
    date_source: DateSource | None = None
    approx_bucket: ApproxBucket | None = None
    resolved_timestamp: str | None = None
    counter_seq: int | None = None
    requires_staged_write: bool = False
    media_type: MediaType | None = None
    format_ext: str | None = None
    target_tz: str | None = None
    reason: str = ""


class CleanupAction(BaseModel):
    """Post-execution cleanup item (strictly OS junk per DEC-044)."""

    model_config = ConfigDict(frozen=True)

    path: str
    kind: Literal["os_junk"] = "os_junk"


class PlanWarning(BaseModel):
    """Non-fatal warning surfaced in DryRunPlan preview."""

    model_config = ConfigDict(frozen=True)

    code: str
    message: str
    path: str | None = None


class DryRunPlan(BaseModel):
    """Immutable Dry-Run plan snapshot awaiting explicit user approval."""

    model_config = ConfigDict(frozen=True)

    plan_token: str
    created_at: datetime
    expires_at: datetime
    index_version: int
    mode: PlanMode
    source_scope: list[ScopedFileSnapshot] = Field(default_factory=list)
    archive_actions: list[PlannedAction] = Field(default_factory=list)
    review_actions: list[PlannedAction] = Field(default_factory=list)
    needs_date_actions: list[PlannedAction] = Field(default_factory=list)
    cleanup_actions: list[CleanupAction] = Field(default_factory=list)
    warnings: list[PlanWarning] = Field(default_factory=list)

    @property
    def all_actions(self) -> list[PlannedAction]:
        return [*self.archive_actions, *self.review_actions, *self.needs_date_actions]


class NeedsDateFilter(BaseModel):
    """Filter criteria for selecting items in _needs_date/."""

    model_config = ConfigDict(frozen=True)

    batch_id: str | None = None
    folder: str | None = None
    camera: str | None = None
    reason: str | None = None
    item_ids: list[str] | None = None


class NeedsDateResolution(BaseModel):
    """User-supplied resolution action for a NeedsDateBatch."""

    model_config = ConfigDict(frozen=True)

    action: NeedsDateActionType
    value: str | None = None
    confirm_pre_1995: bool = False


class NeedsDateItem(BaseModel):
    """Item surfaced in NeedsDateBatch triage view."""

    model_config = ConfigDict(frozen=True)

    item_id: str
    source_path: str
    current_path: str
    xmp_source_path: str | None = None
    original_inbox_folder: str | None = None
    anomaly_reasons: list[str] = Field(default_factory=list)
    camera: str | None = None
    current_timestamp: str | None = None
    date_source: DateSource | None = None
    candidate_hints: dict[str, object] = Field(default_factory=dict)


class NeedsDateBatch(BaseModel):
    """Grouped _needs_date/ batch returned by PhotoLibraryCore.list_needs_date."""

    model_config = ConfigDict(frozen=True)

    needs_date_batch_id: str
    filter_criteria: NeedsDateFilter
    items: list[NeedsDateItem] = Field(default_factory=list)


class ExecutionError(BaseModel):
    """Per-item or batch error recorded during Stage 8 execution."""

    model_config = ConfigDict(frozen=True)

    item_id: str | None = None
    path: str | None = None
    code: str
    message: str


class ExecutionResult(BaseModel):
    """Outcome summary returned by PhotoLibraryCore.execute_plan."""

    model_config = ConfigDict(frozen=True)

    plan_token: str
    status: ExecutionStatus
    archived_count: int = 0
    quarantined_count: int = 0
    needs_date_count: int = 0
    unlinked_junk_count: int = 0
    error_isolated_count: int = 0
    errors: list[ExecutionError] = Field(default_factory=list)


class ProgressEvent(BaseModel):
    """Progress telemetry emitted during indexing, planning, and execution."""

    model_config = ConfigDict(frozen=True)

    stage: str
    processed_count: int
    total_count: int
    current_item: str | None = None
    message: str


class ReconcileReport(BaseModel):
    """Summary of Crash-Reconcile First Steps 0-3."""

    model_config = ConfigDict(frozen=True)

    pruned_planned_count: int = 0
    aborted_executing_plans: int = 0
    reconciled_staged_count: int = 0
    reconciled_pre_hash_count: int = 0
    rolled_back_count: int = 0
    cleaned_tmp_count: int = 0
    cleaned_partial_count: int = 0
    conflicts: list[str] = Field(default_factory=list)


class RollbackSnapshot(BaseModel):
    """Pre-plan NEEDS_DATE state preserved for crash recovery."""

    model_config = ConfigDict(frozen=True)

    current_path: str
    xmp_source_path: str | None = None
    original_xmp_sha256: str | None = None
    resolved_timestamp: str | None = None
    date_precision: DatePrecision | None = None
    date_source: DateSource | None = None
    approx_bucket: ApproxBucket | None = None
    counter_seq: int | None = None
    pre_1995_confirmed: bool = False


class IndexMetadataRecord(BaseModel):
    """Row from index_metadata singleton table."""

    model_config = ConfigDict(frozen=True)

    schema_version: int
    index_version: int
    perceptual_hash_algo_version: str
    last_scan_at: str | None = None


class ArchiveItemRecord(BaseModel):
    """Row stored in archive_items."""

    model_config = ConfigDict(frozen=True)

    path: str
    media_type: MediaType
    format_ext: str
    size: int
    mtime: int
    width: int | None = None
    height: int | None = None
    original_sha256: str
    post_edit_sha256: str | None = None
    xmp_sha256: str | None = None
    pixel_hash: str | None = None
    perceptual_hash: int | None = None
    exif_make: str | None = None
    exif_model: str | None = None
    exif_completeness_score: int = 0
    content_identifier: str | None = None
    original_exif_date: str | None = None
    date_precision: DatePrecision
    date_source: DateSource | None = None
    approx_bucket: ApproxBucket | None = None
    resolved_timestamp: str | None = None
    counter_seq: int | None = None
    is_unreadable: bool = False
    error_note: str | None = None
    updated_at: str


class FolderCursorRecord(BaseModel):
    """Monotonic folder-level cursor for month_approx/year_approx naming."""

    model_config = ConfigDict(frozen=True)

    folder_key: str
    anchor_date: str
    anchor_time: str
    max_counter_seq: int = 0


class DryRunPlanRecord(BaseModel):
    """Persisted dry_run_plans row."""

    model_config = ConfigDict(frozen=True)

    plan_token: str
    created_at: str
    expires_at: str
    mode: PlanMode
    index_version: int
    source_scope_json: str
    plan_payload_json: str
    status: PlanStatus


class StagingJournalRecord(BaseModel):
    """Persisted staging_journal row tracking crash-safe Stage 8 state."""

    model_config = ConfigDict(frozen=True)

    item_id: str
    item_type: ItemType
    needs_date_batch_id: str | None = None
    source_path: str
    current_path: str
    file_size: int = 0
    staged_tmp_path: str | None = None
    staged_xmp_tmp_path: str | None = None
    target_path: str | None = None
    xmp_source_path: str | None = None
    xmp_target_path: str | None = None
    media_target_placed: bool = False
    original_inbox_folder: str | None = None
    anomaly_reasons_json: str = "[]"
    pre_1995_confirmed: bool = False
    richer_exif_for_phase2: bool = False
    original_sha256: str
    post_edit_sha256: str | None = None
    original_xmp_sha256: str | None = None
    post_edit_xmp_sha256: str | None = None
    pixel_hash: str | None = None
    perceptual_hash: int | None = None
    width: int | None = None
    height: int | None = None
    exif_make: str | None = None
    exif_model: str | None = None
    exif_completeness_score: int = 0
    content_identifier: str | None = None
    original_exif_date: str | None = None
    date_precision: DatePrecision | None = None
    date_source: DateSource | None = None
    approx_bucket: ApproxBucket | None = None
    resolved_timestamp: str | None = None
    counter_seq: int | None = None
    prior_execution_state: Literal["NEEDS_DATE"] | None = None
    rollback_snapshot: str | None = None
    execution_state: ExecutionState
    planned_action: PlannedActionType | None = None
    plan_token: str | None = None
    created_at: str
    updated_at: str


class PreferenceRecord(BaseModel):
    """Persisted preference_memory row."""

    model_config = ConfigDict(frozen=True)

    key: PreferenceKey
    value: float
    updated_at: str | None = None
    updated_by: PreferenceUpdatedBy = "default"


class PreferenceSnapshot(BaseModel):
    """Resolved M1.2 preference thresholds clamped inside safe Guardrails bounds."""

    model_config = ConfigDict(frozen=True)

    blur_laplacian_threshold: float
    exposure_clip_ratio: float
    variant_similarity_threshold: float
    burst_similarity_threshold: float
    records: list[PreferenceRecord] = Field(default_factory=list)


class PreferenceChangeItem(BaseModel):
    """Single key before/after threshold delta inside PendingPreferenceChange."""

    model_config = ConfigDict(frozen=True)

    key: PreferenceKey
    previous_value: float
    proposed_value: float


class PendingPreferenceChange(BaseModel):
    """Confirmation-gated preference mutation proposal (DEC-050)."""

    model_config = ConfigDict(frozen=True)

    proposal_token: str
    key: PreferenceKey | Literal["all"]
    previous_value: float | None = None
    proposed_value: float | None = None
    reset: bool = False
    changes: list[PreferenceChangeItem] = Field(default_factory=list)
    created_at: datetime
    expires_at: datetime
