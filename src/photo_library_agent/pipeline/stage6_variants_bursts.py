"""Stage 5b (Tier 1/2 Variants) and Stage 6 (6a Burst -> 6b Global Variants -> 6c Keeper)."""

from __future__ import annotations

import gc
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from photo_library_agent.config import RuntimeConfig
from photo_library_agent.contracts import (
    PlanMode,
    PlannedAction,
    PlanWarning,
    ProgressEvent,
    StagingJournalRecord,
    normalize_nfc_casefold,
)
from photo_library_agent.db.store import ArchiveComparisonTable
from photo_library_agent.errors import VolumeIOError
from photo_library_agent.pipeline.stage1_hygiene import (
    PipelineCandidate,
    StagingDestinationAllocator,
    get_tag,
)
from photo_library_agent.pipeline.stage2_dedup import quarantine_existing_needs_date_row
from photo_library_agent.pipeline.stage4_companions import STILL_COMPANION_EXTS
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.magic_bytes import RAW_EXTS
from photo_library_agent.tools.media_decoder import (
    MAX_HAMMING_CHUNK_SIZE,
    CorruptedImageError,
    compute_quality_metrics,
    encode_image_for_vlm,
    int64_to_uint64,
    iter_hamming_similarity_chunks,
)
from photo_library_agent.tools.vlm_provider import (
    BurstFrameInput,
    LocalModelProvider,
    VLMProviderError,
)

_CLEAN_BURST_PRECISIONS = frozenset({"exact", "filename_parsed", "shifted_clock"})
_NATURAL_SPLIT_RE = re.compile(r"(\d+)")
_FORMAT_RANK: dict[str, int] = {
    ".heic": 3,
    ".heif": 3,
    ".png": 3,
    ".tiff": 3,
    ".tif": 3,
    ".jpg": 2,
    ".jpeg": 2,
}


def _natural_name_key(name: str) -> tuple[tuple[int, int | str], ...]:
    norm = normalize_nfc_casefold(name)
    out: list[tuple[int, int | str]] = []
    for part in _NATURAL_SPLIT_RE.split(norm):
        if not part:
            continue
        if part.isdigit():
            out.append((0, int(part)))
        else:
            out.append((1, part))
    return tuple(out)


def _format_priority_rank(ext: str) -> int:
    norm = ext.lower()
    if norm in _FORMAT_RANK:
        return _FORMAT_RANK[norm]
    if norm in RAW_EXTS:
        return 1
    return 0


def _variant_rank_tuple(
    width: int | None,
    height: int | None,
    format_ext: str,
    exif_score: int,
    file_size: int,
    filename: str,
) -> tuple[int, int, int, int, str]:
    """Shared global variant rank key (pixels -> format tier -> EXIF -> size -> name)."""
    pixels = (width or 0) * (height or 0)
    return (
        -pixels,
        -_format_priority_rank(format_ext),
        -exif_score,
        -file_size,
        normalize_nfc_casefold(filename),
    )


def _variant_keeper_sort_key(cand: PipelineCandidate) -> tuple[int, int, int, int, str]:
    """Global variant keeper rank (ADR-004): pixels -> format tier -> EXIF -> size -> name."""
    return _variant_rank_tuple(
        cand.width,
        cand.height,
        cand.format_ext,
        cand.exif_completeness_score,
        cand.file_size,
        cand.source_path.name,
    )


def _nd_row_variant_sort_key(row: StagingJournalRecord) -> tuple[int, int, int, int, str]:
    """Equivalent global variant rank key for existing _needs_date/ journal records."""
    ext = Path(row.current_path).suffix.lower()
    return _variant_rank_tuple(
        row.width,
        row.height,
        ext,
        row.exif_completeness_score,
        row.file_size,
        Path(row.source_path).name,
    )


def _parse_subsec_microseconds(cand: PipelineCandidate) -> int:
    raw = get_tag(
        cand.tags,
        "ExifIFD:SubSecTimeOriginal",
        "EXIF:SubSecTimeOriginal",
    )
    if raw is None:
        return 0
    digits = "".join(ch for ch in str(raw).strip() if ch.isdigit())
    if not digits:
        return 0
    return int(digits[:6].ljust(6, "0"))


def _parse_burst_timestamp(cand: PipelineCandidate) -> tuple[bool, datetime] | None:
    if not cand.resolved_timestamp:
        return None
    try:
        dt = datetime.fromisoformat(cand.resolved_timestamp)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return True, dt.astimezone(UTC).replace(tzinfo=None)
    return False, dt


def _timestamps_within_burst_window(
    t1: tuple[bool, datetime],
    t2: tuple[bool, datetime],
    *,
    window_sec: float = 5.0,
) -> bool:
    return abs((t2[1] - t1[1]).total_seconds()) <= window_sec


def _phash_similarity(ph1_i64: int, ph2_i64: int) -> float:
    u1 = int64_to_uint64(ph1_i64)
    u2 = int64_to_uint64(ph2_i64)
    return 1.0 - (int((u1 ^ u2).bit_count()) / 64.0)


def _burst_device_group_key(cand: PipelineCandidate) -> tuple[str, str] | None:
    if cand.exif_make or cand.exif_model:
        return (
            (cand.exif_make or "").strip().casefold(),
            (cand.exif_model or "").strip().casefold(),
        )
    if cand.width and cand.height and cand.width > 0 and cand.height > 0:
        long_side = max(cand.width, cand.height)
        short_side = min(cand.width, cand.height)
        return ("__unknown_device__", f"{long_side}x{short_side}")
    return None


def _matches_archive_variant(
    candidates: Sequence[PipelineCandidate],
    archive_table: ArchiveComparisonTable,
    *,
    variant_similarity_threshold: float,
) -> set[str]:
    """Return item_ids matching non-exempt archived photos using chunked Hamming similarity."""
    if not candidates or len(archive_table.paths) == 0:
        return set()

    nonraw_phashes: list[int] = []
    raw_phashes: list[int] = []
    for idx in range(len(archive_table.paths)):
        if archive_table.media_types[idx] != "photo" or not archive_table.has_phash[idx]:
            continue
        ph_u64 = int(archive_table.phashes_u64[idx])
        if archive_table.format_exts[idx].lower() in RAW_EXTS:
            raw_phashes.append(ph_u64)
        else:
            nonraw_phashes.append(ph_u64)

    matched_ids: set[str] = set()
    query_cands = [
        c for c in candidates if c.media_type == "photo" and c.perceptual_hash is not None
    ]
    if not query_cands:
        return matched_ids

    # 1. Check all query photos against archived non-RAW photos
    if nonraw_phashes:
        corpus_nonraw = np.array(nonraw_phashes, dtype=np.uint64)
        queries_u64 = np.array(
            [int64_to_uint64(c.perceptual_hash or 0) for c in query_cands], dtype=np.uint64
        )
        for start, sim_chunk in iter_hamming_similarity_chunks(
            queries_u64, corpus_nonraw, chunk_size=MAX_HAMMING_CHUNK_SIZE
        ):
            row_hits = np.any(sim_chunk >= variant_similarity_threshold, axis=1)
            for row_offset, hit in enumerate(row_hits):
                if hit:
                    matched_ids.add(query_cands[start + row_offset].item_id)

    # 2. Check non-DEC-051-exempt query photos against archived RAWs (DEC-035/051 exempts
    # strictly incoming .jpg/.jpeg/.heic/.heif; non-exempt .png/.tiff/RAW still deduplicate).
    nonexempt_queries = [
        c
        for c in query_cands
        if c.item_id not in matched_ids and c.format_ext not in STILL_COMPANION_EXTS
    ]
    if nonexempt_queries and raw_phashes:
        corpus_raw = np.array(raw_phashes, dtype=np.uint64)
        raw_q_u64 = np.array(
            [int64_to_uint64(c.perceptual_hash or 0) for c in nonexempt_queries],
            dtype=np.uint64,
        )
        for start, sim_chunk in iter_hamming_similarity_chunks(
            raw_q_u64, corpus_raw, chunk_size=MAX_HAMMING_CHUNK_SIZE
        ):
            row_hits = np.any(sim_chunk >= variant_similarity_threshold, axis=1)
            for row_offset, hit in enumerate(row_hits):
                if hit:
                    matched_ids.add(nonexempt_queries[start + row_offset].item_id)

    return matched_ids


def _dedup_variant_components(
    candidates: Sequence[PipelineCandidate],
    *,
    variant_similarity_threshold: float,
    burst_id_by_item: dict[str, str] | None = None,
) -> tuple[list[PipelineCandidate], list[PipelineCandidate]]:
    """Run symmetric union-find variant dedup excluding intra-burst pairs (DEC-041)."""
    photo_cands = [
        c for c in candidates if c.media_type == "photo" and c.perceptual_hash is not None
    ]
    n = len(photo_cands)
    if n <= 1:
        return list(candidates), []

    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    phashes_u64 = np.array(
        [int64_to_uint64(c.perceptual_hash or 0) for c in photo_cands], dtype=np.uint64
    )
    burst_map = burst_id_by_item or {}

    for start, sim_chunk in iter_hamming_similarity_chunks(
        phashes_u64, phashes_u64, chunk_size=MAX_HAMMING_CHUNK_SIZE
    ):
        for offset in range(sim_chunk.shape[0]):
            i = start + offset
            b_i = burst_map.get(photo_cands[i].item_id)
            hits = np.flatnonzero(sim_chunk[offset, i + 1 :] >= variant_similarity_threshold)
            for rel_j in hits:
                j = i + 1 + int(rel_j)
                b_j = burst_map.get(photo_cands[j].item_id)
                # DEC-041: never compare pairs belonging to the same Stage 6a burst cluster.
                if b_i is not None and b_i == b_j:
                    continue
                _union(i, j)

    comps: dict[int, list[PipelineCandidate]] = defaultdict(list)
    for idx, cand in enumerate(photo_cands):
        comps[_find(idx)].append(cand)

    loser_ids: set[str] = set()
    for members in comps.values():
        if len(members) <= 1:
            continue
        ordered = sorted(members, key=_variant_keeper_sort_key)
        # Keep items in priority order, defeating cand ONLY via a kept non-same-burst winner
        # (prevents lower-priority external bridges from killing intra-burst siblings per CODE-002).
        kept_in_comp: list[PipelineCandidate] = []
        for member in ordered:
            m_bid = burst_map.get(member.item_id)
            defeated = any(
                burst_map.get(keeper.item_id) is None or burst_map.get(keeper.item_id) != m_bid
                for keeper in kept_in_comp
            )
            if defeated:
                loser_ids.add(member.item_id)
            else:
                kept_in_comp.append(member)

    survivors: list[PipelineCandidate] = []
    losers: list[PipelineCandidate] = []
    for cand in candidates:
        if cand.item_id in loser_ids:
            losers.append(cand)
        else:
            survivors.append(cand)
    return survivors, losers


def run_stage5b_tier12_variants(
    needs_date_cands: list[PipelineCandidate],
    archive_table: ArchiveComparisonTable,
    remaining_needs_date_rows: Sequence[StagingJournalRecord],
    config: RuntimeConfig,
    allocator: StagingDestinationAllocator,
    review_actions: list[PlannedAction],
    referenced_needs_date_paths: list[Path],
    quarantined_needs_date_ids: set[str],
    *,
    variant_similarity_threshold: float,
) -> list[PipelineCandidate]:
    """Stage 5b visual variant dedup for Tier 1/2 _inbox/ items before writing _needs_date/."""
    if not needs_date_cands:
        return []

    quarantined_reasons: dict[str, str] = {}

    # 1. Tier 1/2 against indexed <ARCHIVE_ROOT> (respecting DEC-035/051 RAW exemption)
    arc_hits = _matches_archive_variant(
        needs_date_cands, archive_table, variant_similarity_threshold=variant_similarity_threshold
    )
    for item_id in arc_hits:
        quarantined_reasons[item_id] = "variant_of_archive"

    # 2. Tier 1/2 against existing _needs_date/ using §5.2.3 keeper priority comparison
    nd_photo_rows = [
        row
        for row in remaining_needs_date_rows
        if row.item_id not in quarantined_needs_date_ids and row.perceptual_hash is not None
    ]
    if nd_photo_rows:
        nd_phashes = np.array(
            [int64_to_uint64(r.perceptual_hash or 0) for r in nd_photo_rows], dtype=np.uint64
        )
        active_tier12 = [
            c
            for c in needs_date_cands
            if c.item_id not in quarantined_reasons
            and c.media_type == "photo"
            and c.perceptual_hash is not None
        ]
        if active_tier12:
            q_u64 = np.array(
                [int64_to_uint64(c.perceptual_hash or 0) for c in active_tier12], dtype=np.uint64
            )
            for start, sim_chunk in iter_hamming_similarity_chunks(
                q_u64, nd_phashes, chunk_size=MAX_HAMMING_CHUNK_SIZE
            ):
                for row_offset in range(sim_chunk.shape[0]):
                    hits = np.flatnonzero(sim_chunk[row_offset] >= variant_similarity_threshold)
                    if hits.size == 0:
                        continue
                    cand = active_tier12[start + row_offset]
                    cand_rank = _variant_keeper_sort_key(cand)
                    matched_rows = [nd_photo_rows[int(hit_idx)] for hit_idx in hits]
                    best_nd_rank = min(_nd_row_variant_sort_key(r) for r in matched_rows)
                    # Existing _needs_date/ wins equal-rank ties (no unnecessary churn).
                    if cand_rank < best_nd_rank:
                        for nd_row in matched_rows:
                            if nd_row.item_id not in quarantined_needs_date_ids:
                                quarantined_needs_date_ids.add(nd_row.item_id)
                                quarantine_existing_needs_date_row(
                                    nd_row,
                                    config,
                                    allocator,
                                    review_actions,
                                    referenced_needs_date_paths,
                                    bucket="variants",
                                    reason="variant_superseded_by_higher_priority",
                                )
                    else:
                        quarantined_reasons[cand.item_id] = "variant_of_existing_needs_date"
                        for nd_row in matched_rows:
                            referenced_needs_date_paths.append(Path(nd_row.current_path))
                            if nd_row.xmp_source_path:
                                referenced_needs_date_paths.append(Path(nd_row.xmp_source_path))

    # 3. Within Tier 1/2 batch: highest variant priority stays for _needs_date/
    after_ext = [c for c in needs_date_cands if c.item_id not in quarantined_reasons]
    batch_survivors, batch_losers = _dedup_variant_components(
        after_ext, variant_similarity_threshold=variant_similarity_threshold
    )
    for loser in batch_losers:
        quarantined_reasons[loser.item_id] = "variant_tier12_batch"

    for cand in needs_date_cands:
        if cand.item_id in quarantined_reasons:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand, "variants", quarantined_reasons[cand.item_id]
                )
            )
    return batch_survivors


def _deterministic_burst_keeper_key(cand: PipelineCandidate) -> tuple[float, float, int, int, str]:
    blur_score = cand.blur_laplacian_score if cand.blur_laplacian_score is not None else -1.0
    clip_ratio = cand.exposure_clip_ratio if cand.exposure_clip_ratio is not None else 1.0
    return (
        -blur_score,
        clip_ratio,
        -cand.exif_completeness_score,
        -cand.file_size,
        normalize_nfc_casefold(cand.source_path.name),
    )


def run_stage6_bursts_and_variants(
    clean_candidates: list[PipelineCandidate],
    archive_table: ArchiveComparisonTable,
    remaining_needs_date_rows: Sequence[StagingJournalRecord],
    config: RuntimeConfig,
    exiftool: ExifToolBatchAdapter,
    allocator: StagingDestinationAllocator,
    review_actions: list[PlannedAction],
    referenced_needs_date_paths: list[Path],
    quarantined_needs_date_ids: set[str],
    *,
    mode: PlanMode,
    variant_similarity_threshold: float,
    burst_similarity_threshold: float,
    tier12_needs_date_cands: Sequence[PipelineCandidate] = (),
    vlm_provider: LocalModelProvider | None = None,
    warnings: list[PlanWarning] | None = None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> tuple[list[PipelineCandidate], list[PipelineCandidate]]:
    """Execute Stage 6 in DEC-041 order (Step 6a -> Step 6b -> Step 6c), keeping Tier 1/2 in 6b."""
    tier12_ids = {c.item_id for c in tier12_needs_date_cands}
    combined_candidates = [*clean_candidates, *tier12_needs_date_cands]
    if not combined_candidates:
        return [], []

    # Step 6a: Burst detection strictly across clean, non-approx, non-manual_mtime photos (DEC-054)
    eligible_by_device: dict[
        tuple[str, str],
        list[tuple[tuple[bool, datetime], int, PipelineCandidate]],
    ] = defaultdict(list)
    for cand in clean_candidates:
        if cand.media_type != "photo" or cand.perceptual_hash is None:
            continue
        if cand.date_precision not in _CLEAN_BURST_PRECISIONS:
            continue
        if cand.date_source == "manual_mtime":
            continue
        dev_key = _burst_device_group_key(cand)
        parsed_ts = _parse_burst_timestamp(cand)
        if dev_key is None or parsed_ts is None:
            continue
        eligible_by_device[dev_key].append((parsed_ts, _parse_subsec_microseconds(cand), cand))

    burst_id_by_item: dict[str, str] = {}
    burst_cluster_counter = 0
    for dev_key in sorted(eligible_by_device):
        items = eligible_by_device[dev_key]
        items.sort(
            key=lambda row: (
                row[0][1],
                row[1],
                _natural_name_key(row[2].source_path.name),
                row[2].item_id,
            )
        )
        cur_group: list[tuple[tuple[bool, datetime], PipelineCandidate]] = []
        for parsed_ts, _subsec, cand in items:
            if not cur_group:
                cur_group = [(parsed_ts, cand)]
                continue
            prev_ts, prev_cand = cur_group[-1]
            if (
                prev_cand.perceptual_hash is not None
                and cand.perceptual_hash is not None
                and _timestamps_within_burst_window(prev_ts, parsed_ts, window_sec=5.0)
                and _phash_similarity(prev_cand.perceptual_hash, cand.perceptual_hash)
                >= burst_similarity_threshold
            ):
                cur_group.append((parsed_ts, cand))
            else:
                if len(cur_group) >= 2:
                    burst_cluster_counter += 1
                    bid = f"burst_{burst_cluster_counter}"
                    for _ts, member in cur_group:
                        burst_id_by_item[member.item_id] = bid
                cur_group = [(parsed_ts, cand)]
        if len(cur_group) >= 2:
            burst_cluster_counter += 1
            bid = f"burst_{burst_cluster_counter}"
            for _ts, member in cur_group:
                burst_id_by_item[member.item_id] = bid

    # Step 6b: Global visual similarity (symmetric across clean + Tier 1/2, excl. same burst)
    quarantined_variant_reasons: dict[str, str] = {}

    arc_variant_hits = _matches_archive_variant(
        clean_candidates,
        archive_table,
        variant_similarity_threshold=variant_similarity_threshold,
    )
    for item_id in arc_variant_hits:
        quarantined_variant_reasons[item_id] = "variant_of_archive"

    after_arc = [c for c in combined_candidates if c.item_id not in quarantined_variant_reasons]

    # Compare surviving active items against remaining _needs_date/ via §5.2.3 keeper priority
    nd_rows_active = [
        row
        for row in remaining_needs_date_rows
        if row.item_id not in quarantined_needs_date_ids and row.perceptual_hash is not None
    ]
    active_photos = [
        c for c in after_arc if c.media_type == "photo" and c.perceptual_hash is not None
    ]
    if nd_rows_active and active_photos:
        nd_phashes = np.array(
            [int64_to_uint64(r.perceptual_hash or 0) for r in nd_rows_active],
            dtype=np.uint64,
        )
        q_u64 = np.array(
            [int64_to_uint64(c.perceptual_hash or 0) for c in active_photos],
            dtype=np.uint64,
        )
        active_losers_vs_nd: set[str] = set()
        nd_hits_by_idx: dict[int, list[PipelineCandidate]] = defaultdict(list)
        for start, sim_chunk in iter_hamming_similarity_chunks(
            q_u64, nd_phashes, chunk_size=MAX_HAMMING_CHUNK_SIZE
        ):
            for row_offset in range(sim_chunk.shape[0]):
                cand = active_photos[start + row_offset]
                hits = np.flatnonzero(sim_chunk[row_offset] >= variant_similarity_threshold)
                if hits.size == 0:
                    continue
                matched_rows = [nd_rows_active[int(h)] for h in hits]
                cand_rank = _variant_keeper_sort_key(cand)
                best_nd_rank = min(_nd_row_variant_sort_key(r) for r in matched_rows)
                cand_wins = (
                    cand_rank <= best_nd_rank
                    if cand.item_id not in tier12_ids
                    else cand_rank < best_nd_rank
                )
                if not cand_wins:
                    active_losers_vs_nd.add(cand.item_id)
                for h_idx in hits:
                    nd_hits_by_idx[int(h_idx)].append(cand)

        for item_id in active_losers_vs_nd:
            quarantined_variant_reasons[item_id] = "variant_of_existing_needs_date"

        for nd_idx, matched_active in nd_hits_by_idx.items():
            nd_row = nd_rows_active[nd_idx]
            if nd_row.item_id in quarantined_needs_date_ids:
                continue
            nd_rank = _nd_row_variant_sort_key(nd_row)
            any_active_wins = any(
                (
                    _variant_keeper_sort_key(c) <= nd_rank
                    if c.item_id not in tier12_ids
                    else _variant_keeper_sort_key(c) < nd_rank
                )
                for c in matched_active
            )
            if any_active_wins:
                quarantined_needs_date_ids.add(nd_row.item_id)
                quarantine_existing_needs_date_row(
                    nd_row,
                    config,
                    allocator,
                    review_actions,
                    referenced_needs_date_paths,
                    bucket="variants",
                    reason="variant_superseded_by_higher_priority",
                )
            else:
                referenced_needs_date_paths.append(Path(nd_row.current_path))
                if nd_row.xmp_source_path:
                    referenced_needs_date_paths.append(Path(nd_row.xmp_source_path))

        after_arc = [c for c in after_arc if c.item_id not in active_losers_vs_nd]

    after_6b, batch_variant_losers = _dedup_variant_components(
        after_arc,
        variant_similarity_threshold=variant_similarity_threshold,
        burst_id_by_item=burst_id_by_item,
    )
    for loser in batch_variant_losers:
        quarantined_variant_reasons[loser.item_id] = "variant_batch"

    for cand in combined_candidates:
        if cand.item_id in quarantined_variant_reasons:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand, "variants", quarantined_variant_reasons[cand.item_id]
                )
            )

    clean_after_6b = [c for c in after_6b if c.item_id not in tier12_ids]
    tier12_after_6b = [c for c in after_6b if c.item_id in tier12_ids]

    # Step 6c: Burst keeper selection on clean clusters with >= 2 survivors
    clusters_by_id: dict[str, list[PipelineCandidate]] = defaultdict(list)
    for cand in clean_after_6b:
        cand_bid = burst_id_by_item.get(cand.item_id)
        if cand_bid is not None:
            clusters_by_id[cand_bid].append(cand)

    multi_clusters = [group for group in clusters_by_id.values() if len(group) >= 2]
    if not multi_clusters:
        return clean_after_6b, tier12_after_6b

    corrupt_burst_ids: set[str] = set()
    corrupt_burst_reasons: dict[str, str] = {}
    burst_loser_ids: set[str] = set()
    if vlm_provider is not None:
        gc.collect()

    total_clusters = len(multi_clusters)
    for c_idx, raw_cluster in enumerate(multi_clusters, start=1):
        if on_progress is not None:
            on_progress(
                ProgressEvent(
                    stage="stage6c_burst_pick",
                    processed_count=c_idx,
                    total_count=total_clusters,
                    current_item=str(raw_cluster[0].current_path),
                    message=f"Selecting burst keeper ({c_idx}/{total_clusters})",
                )
            )

        clean_cluster: list[PipelineCandidate] = []
        for member in raw_cluster:
            if member.blur_laplacian_score is None or member.exposure_clip_ratio is None:
                try:
                    metrics = compute_quality_metrics(
                        member.current_path,
                        is_raw=(member.format_ext in RAW_EXTS),
                        exiftool=exiftool,
                    )
                except VolumeIOError:
                    raise
                except CorruptedImageError as exc:
                    corrupt_burst_ids.add(member.item_id)
                    corrupt_burst_reasons[member.item_id] = f"corrupt_during_burst_pick: {exc}"
                    continue
                if metrics is not None:
                    member.blur_laplacian_score = metrics.blur_laplacian_score
                    member.exposure_clip_ratio = metrics.exposure_clip_ratio
                    member.dark_ratio = metrics.dark_ratio
                    member.bright_ratio = metrics.bright_ratio
            clean_cluster.append(member)

        if len(clean_cluster) < 2:
            continue

        ordered_det = sorted(clean_cluster, key=_deterministic_burst_keeper_key)
        winner = ordered_det[0]

        if vlm_provider is not None:
            encoded_inputs: list[BurstFrameInput] = []
            missing_preview = False
            for idx_in_cluster, member in enumerate(ordered_det):
                try:
                    encoded = encode_image_for_vlm(
                        member.current_path,
                        is_raw=(member.format_ext in RAW_EXTS),
                        exiftool=exiftool,
                    )
                except VolumeIOError:
                    raise
                except CorruptedImageError:
                    missing_preview = True
                    break
                if encoded is None:
                    missing_preview = True
                    break
                encoded_inputs.append(
                    BurstFrameInput(
                        index=idx_in_cluster,
                        filename=member.source_path.name,
                        image_jpeg_b64=encoded,
                        blur_laplacian_score=member.blur_laplacian_score,
                        exposure_clip_ratio=member.exposure_clip_ratio,
                    )
                )

            if not missing_preview and len(encoded_inputs) >= 2:
                try:
                    choice = vlm_provider.pick_burst_keeper(encoded_inputs)
                    if 0 <= choice.selected_index < len(ordered_det):
                        winner = ordered_det[choice.selected_index]
                    elif warnings is not None:
                        warnings.append(
                            PlanWarning(
                                code="vlm_burst_index_out_of_range",
                                message="VLM burst index invalid; used deterministic keeper.",
                                path=str(winner.current_path),
                            )
                        )
                except VLMProviderError as exc:
                    if warnings is not None:
                        warnings.append(
                            PlanWarning(
                                code="vlm_burst_fallback",
                                message=(
                                    f"VLM burst selection fallback to deterministic pick: {exc}"
                                ),
                                path=str(winner.current_path),
                            )
                        )

        for member in ordered_det:
            if member.item_id != winner.item_id:
                burst_loser_ids.add(member.item_id)

    final_survivors: list[PipelineCandidate] = []
    for cand in clean_after_6b:
        if cand.item_id in corrupt_burst_ids:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand, "corrupted", corrupt_burst_reasons[cand.item_id]
                )
            )
        elif cand.item_id in burst_loser_ids:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(cand, "bursts", "burst_non_keeper")
            )
        else:
            final_survivors.append(cand)
    return final_survivors, tier12_after_6b
