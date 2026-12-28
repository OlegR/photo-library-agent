"""Stage 7 Quality & Framing Gate (Laplacian blur, Rec.601 exposure, DEC-049 RAW, VLM)."""

from __future__ import annotations

import gc
from collections.abc import Callable

from photo_library_agent.contracts import PlannedAction, PlanWarning, ProgressEvent
from photo_library_agent.errors import VolumeIOError
from photo_library_agent.pipeline.stage1_hygiene import (
    PipelineCandidate,
    StagingDestinationAllocator,
)
from photo_library_agent.tools.exiftool_adapter import ExifToolBatchAdapter
from photo_library_agent.tools.magic_bytes import RAW_EXTS
from photo_library_agent.tools.media_decoder import (
    MAX_VLM_DEFAULT_EDGE_PX,
    CorruptedImageError,
    compute_quality_metrics,
    encode_image_for_vlm,
)
from photo_library_agent.tools.vlm_provider import LocalModelProvider, VLMProviderError


def run_stage7_quality(
    candidates: list[PipelineCandidate],
    exiftool: ExifToolBatchAdapter,
    allocator: StagingDestinationAllocator,
    review_actions: list[PlannedAction],
    *,
    blur_laplacian_threshold: float,
    exposure_clip_ratio_threshold: float,
    vlm_provider: LocalModelProvider | None = None,
    warnings: list[PlanWarning] | None = None,
    on_progress: Callable[[ProgressEvent], None] | None = None,
) -> list[PipelineCandidate]:
    """Quarantine blurry, over/under-clipped, or VLM bad_framing photos to _review/low_quality/."""
    if not candidates:
        return []

    det_survivors: list[PipelineCandidate] = []
    photo_total = sum(1 for c in candidates if c.media_type == "photo")
    processed_photos = 0

    for cand in candidates:
        if cand.media_type != "photo":
            det_survivors.append(cand)
            continue

        processed_photos += 1
        if on_progress is not None:
            on_progress(
                ProgressEvent(
                    stage="stage7_quality",
                    processed_count=processed_photos,
                    total_count=photo_total,
                    current_item=str(cand.current_path),
                    message=f"Evaluating quality {cand.current_path.name}",
                )
            )

        is_raw = cand.format_ext in RAW_EXTS
        if cand.blur_laplacian_score is None or cand.exposure_clip_ratio is None:
            try:
                metrics = compute_quality_metrics(
                    cand.current_path, is_raw=is_raw, exiftool=exiftool
                )
            except VolumeIOError:
                raise
            except CorruptedImageError as exc:
                review_actions.append(
                    allocator.allocate_quarantine_for_candidate(
                        cand, "corrupted", f"corrupt_during_stage7_quality: {exc}"
                    )
                )
                continue

            if metrics is not None:
                cand.blur_laplacian_score = metrics.blur_laplacian_score
                cand.exposure_clip_ratio = metrics.exposure_clip_ratio
                cand.dark_ratio = metrics.dark_ratio
                cand.bright_ratio = metrics.bright_ratio

        if (
            cand.blur_laplacian_score is not None
            and cand.blur_laplacian_score < blur_laplacian_threshold
        ):
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand,
                    "low_quality",
                    f"low_quality_blur:{cand.blur_laplacian_score:.1f}<{blur_laplacian_threshold:.1f}",
                )
            )
            continue

        if (
            cand.exposure_clip_ratio is not None
            and cand.exposure_clip_ratio >= exposure_clip_ratio_threshold
        ):
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand,
                    "low_quality",
                    f"low_quality_exposure:{cand.exposure_clip_ratio:.3f}>={exposure_clip_ratio_threshold:.3f}",
                )
            )
            continue

        det_survivors.append(cand)

    if vlm_provider is None:
        return det_survivors

    framing_targets = [c for c in det_survivors if c.media_type == "photo"]
    if framing_targets:
        gc.collect()

    final_survivors: list[PipelineCandidate] = []
    for idx, cand in enumerate(det_survivors, start=1):
        if cand.media_type != "photo":
            final_survivors.append(cand)
            continue

        if on_progress is not None:
            on_progress(
                ProgressEvent(
                    stage="stage7_vlm_framing",
                    processed_count=idx,
                    total_count=len(det_survivors),
                    current_item=str(cand.current_path),
                    message=f"Checking framing {cand.current_path.name}",
                )
            )

        try:
            encoded = encode_image_for_vlm(
                cand.current_path,
                is_raw=(cand.format_ext in RAW_EXTS),
                exiftool=exiftool,
                max_edge_px=MAX_VLM_DEFAULT_EDGE_PX,
            )
        except VolumeIOError:
            raise
        except CorruptedImageError as exc:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(
                    cand, "corrupted", f"corrupt_during_vlm_framing: {exc}"
                )
            )
            continue

        if encoded is None:
            # Valid RAW lacking embedded preview per DEC-049: skip VLM framing, keep photo.
            final_survivors.append(cand)
            continue

        try:
            verdict = vlm_provider.assess_framing(encoded, filename=cand.source_path.name)
        except VLMProviderError as exc:
            if warnings is not None:
                warnings.append(
                    PlanWarning(
                        code="vlm_framing_fallback",
                        message=f"VLM framing check failed; preserved photo: {exc}",
                        path=str(cand.current_path),
                    )
                )
            final_survivors.append(cand)
            continue

        if verdict.bad_framing:
            review_actions.append(
                allocator.allocate_quarantine_for_candidate(cand, "low_quality", "vlm_bad_framing")
            )
            continue

        final_survivors.append(cand)

    return final_survivors
