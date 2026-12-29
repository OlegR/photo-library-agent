"""Integration tests for M1.2 offline evaluation runner (scripts/run_evals.py)."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from photo_library_agent.errors import PolicyError
from photo_library_agent.tools.media_decoder import compute_quality_metrics
from photo_library_agent.tools.vlm_provider import (
    BurstFrameInput,
    BurstKeeperChoice,
    ClutterCategory,
    ClutterClassification,
    DayBucketClassification,
    FramingAssessment,
    ModelToolTurn,
    OllamaModelAdapter,
    VlmDayBucket,
    VLMProviderError,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import scripts.run_evals as run_evals  # noqa: E402

pytestmark = pytest.mark.integration


class _FakeEvalProvider:
    def __init__(self, *, fail_calls: bool = False) -> None:
        self.fail_calls = fail_calls
        self.unloaded = 0

    def classify_clutter(self, image_jpeg_b64: str, *, filename: str = "") -> ClutterClassification:
        assert image_jpeg_b64
        if self.fail_calls:
            raise VLMProviderError("simulated clutter outage")
        name = filename.lower()
        cats: tuple[ClutterCategory, ...] = (
            "screenshot",
            "photo_of_screen",
            "receipt",
            "document",
            "meme",
        )
        for cat in cats:
            if cat in name:
                return ClutterClassification(category=cat, confidence=0.95, reason=cat)
        return ClutterClassification(category="normal_photo", confidence=0.95, reason="photo")

    def pick_burst_keeper(self, frames: Sequence[BurstFrameInput]) -> BurstKeeperChoice:
        if self.fail_calls:
            raise VLMProviderError("simulated burst outage")
        best = max(
            frames,
            key=lambda f: (
                f.blur_laplacian_score or 0.0,
                -(f.exposure_clip_ratio or 0.0),
            ),
        )
        return BurstKeeperChoice(selected_index=best.index, reason="sharpest")

    def assess_framing(self, image_jpeg_b64: str, *, filename: str = "") -> FramingAssessment:
        assert image_jpeg_b64
        if self.fail_calls:
            raise VLMProviderError("simulated framing outage")
        return FramingAssessment(
            bad_framing=("badframe" in filename.lower()), confidence=0.9, reason="stub"
        )

    def classify_day_bucket(
        self, image_jpeg_b64: str, *, filename: str = ""
    ) -> DayBucketClassification:
        assert image_jpeg_b64
        if self.fail_calls:
            raise VLMProviderError("simulated bucket outage")
        buckets: tuple[VlmDayBucket, ...] = ("morning", "midday", "sunset", "evening", "night")
        for b in buckets:
            if b in filename.lower():
                return DayBucketClassification(bucket=b, confidence=0.9)
        return DayBucketClassification(bucket="midday", confidence=0.5)

    def chat_with_tools(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]] | None = None,
    ) -> ModelToolTurn:
        return ModelToolTurn(content="")

    def unload_model(self) -> None:
        self.unloaded += 1


def test_compact_synthetic_generation_dec049_and_skip_vlm_eval(tmp_path: Path) -> None:
    ds = tmp_path / "eval_ds"
    labels_path = run_evals.generate_synthetic_eval_dataset(ds, compact=True)
    assert labels_path.exists()
    labels = json.loads(labels_path.read_text(encoding="utf-8"))
    assert len(labels["track_a_clutter"]) == 8
    assert len(labels["track_b_quality"]) == 11
    assert len(labels["track_c_variants"]) == 4
    assert len(labels["track_d_bursts"]) == 2
    assert len(labels["track_e_approx"]) == 5

    # Verify DEC-049 RAW boundary inside generated SubIFD DNGs
    assert compute_quality_metrics(ds / "track_b" / "b_005_raw_small_dark.dng", is_raw=True) is None
    q_hi = compute_quality_metrics(ds / "track_b" / "b_006_raw_large_blur.dng", is_raw=True)
    assert q_hi is not None and q_hi.width == 1280 and q_hi.blur_laplacian_score < 30.0

    report = run_evals.evaluate_dataset(ds, skip_vlm=True)
    det = report["models"]["deterministic_only"]
    assert det["track_b_quality"]["passes_nfr3"] is True
    assert det["track_c_variants"]["passes_nfr3"] is True
    assert report["sweeps"]["blur_laplacian_threshold"]["recommended"] is not None

    md = run_evals.format_markdown_report(report)
    assert "deterministic_only" in md
    assert "Threshold Sweep Recommendations" in md


def test_evaluate_dataset_with_provider_factory_unload_and_error_fallback(tmp_path: Path) -> None:
    ds = tmp_path / "eval_ds"
    run_evals.generate_synthetic_eval_dataset(ds, compact=True)
    created: dict[str, _FakeEvalProvider] = {}

    def _factory(model_name: str, _url: str) -> _FakeEvalProvider:
        prov = _FakeEvalProvider(fail_calls=(model_name == "flaky-model"))
        created[model_name] = prov
        return prov

    report = run_evals.evaluate_dataset(
        ds,
        models=("good-model", "flaky-model"),
        provider_factory=_factory,
        max_per_track=8,
    )
    assert created["good-model"].unloaded == 1
    assert created["flaky-model"].unloaded == 1

    good = report["models"]["good-model"]
    assert good["track_a_clutter"]["passes_nfr3"] is True
    assert good["track_b_quality"]["passes_nfr3"] is True
    assert good["track_c_variants"]["passes_nfr3"] is True
    assert good["track_d_bursts"]["vlm_keeper_accuracy"] == 1.0
    assert good["track_e_approx"]["exact_accuracy"] == 1.0

    flaky = report["models"]["flaky-model"]
    assert flaky["track_a_clutter"]["vlm_error_rate"] == 1.0
    assert flaky["track_d_bursts"]["vlm_error_rate"] == 1.0
    assert flaky["track_d_bursts"]["vlm_keeper_accuracy"] == 1.0

    # Non-loopback URLs must always be rejected
    with pytest.raises(PolicyError, match="loopback"):
        run_evals.evaluate_dataset(ds, vlm_base_url="https://example.com", skip_vlm=True)


def test_run_evals_cli_outputs_files_and_exit4_on_offline_vlm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds = tmp_path / "eval_cli"
    out_dir = tmp_path / "out"
    rc = run_evals.main(
        [
            "--dataset-dir",
            str(ds),
            "--generate-synthetic",
            "--compact-synthetic",
            "--skip-vlm",
            "--output-dir",
            str(out_dir),
        ]
    )
    assert rc == 0
    assert list(out_dir.glob("eval_report_*.json"))
    assert list(out_dir.glob("eval_report_*.md"))

    def _offline_unload(self: object) -> None:
        raise VLMProviderError("offline")

    monkeypatch.setattr(OllamaModelAdapter, "unload_model", _offline_unload)
    rc_err = run_evals.main(
        [
            "--dataset-dir",
            str(ds),
            "--models",
            "gemma3:4b",
            "--no-sweep",
            "--output-dir",
            str(out_dir),
        ]
    )
    assert rc_err == 4

    rc_pol = run_evals.main(
        [
            "--dataset-dir",
            str(ds),
            "--skip-vlm",
            "--vlm-url",
            "https://example.com",
            "--output-dir",
            str(out_dir),
        ]
    )
    assert rc_pol == 2


def test_eval_raw_dng_track_c_dec049_framing_mp4_and_burst_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Track C SubIFD/previewless DNG, <1024px RAW framing, empty/OOB burst & MP4."""
    import shutil

    from PIL import Image

    from tests.fixtures.synthetic import write_synthetic_dng

    ds = tmp_path / "edge_ds"
    ds.mkdir(parents=True)
    # 1. Track C DNG with SubIFD preview + previewless DNG (no None crash)
    dng_ok_a = write_synthetic_dng(
        ds / "c_a.dng", preview_size=(160, 120), preview_color=(80, 120, 180)
    )
    dng_ok_b = write_synthetic_dng(
        ds / "c_b.dng", preview_size=(160, 120), preview_color=(80, 120, 180)
    )
    dng_none = write_synthetic_dng(ds / "c_none.dng")

    # 2. Track B <1024px RAW still reaches VLM assess_framing & gracefully survives VLM outage
    raw_sm_bad = write_synthetic_dng(
        ds / "b_raw_badframe.dng", preview_size=(640, 480), preview_color=(40, 40, 40)
    )
    # 3. Track D missing file (burst_inputs empty) + out-of-bounds selected_index fallback
    missing_burst = ds / "missing_burst.jpg"
    ok_burst = ds / "ok_burst.jpg"
    Image.new("RGB", (64, 64), (120, 140, 160)).save(ok_burst, format="JPEG")

    # 4. Track E MP4 keyframe check when ffmpeg is present
    track_e: list[dict[str, Any]] = []
    if shutil.which("ffmpeg") is not None:
        mp4_p = ds / "clip_sunset.mp4"
        assert run_evals._create_synthetic_mp4(mp4_p, Image.new("RGB", (320, 240), (220, 120, 40)))
        track_e.append({"path": mp4_p.name, "media_type": "video", "expected_bucket": "sunset"})
    else:
        jpg_e = ds / "img_sunset.jpg"
        Image.new("RGB", (64, 64), (220, 120, 40)).save(jpg_e, format="JPEG")
        track_e.append({"path": jpg_e.name, "media_type": "photo", "expected_bucket": "sunset"})

    labels = {
        "track_a_clutter": [{"path": "missing_a.jpg", "is_clutter": True}],
        "track_b_quality": [{"path": raw_sm_bad.name, "is_low_quality": True, "is_raw": True}],
        "track_c_variants": [
            {"path_a": dng_ok_a.name, "path_b": dng_ok_b.name, "is_variant": True},
            {"path_a": dng_ok_a.name, "path_b": dng_none.name, "is_variant": False},
        ],
        "track_d_bursts": [
            {
                "burst_group_id": "g_empty",
                "frames": [missing_burst.name],
                "acceptable_keepers": [missing_burst.name],
            },
            {
                "burst_group_id": "g_oob",
                "frames": [ok_burst.name],
                "acceptable_keepers": [ok_burst.name],
            },
        ],
        "track_e_approx": track_e,
    }
    (ds / "labels.json").write_text(json.dumps(labels), encoding="utf-8")

    class _EdgeProvider(_FakeEvalProvider):
        def pick_burst_keeper(self, frames: Sequence[BurstFrameInput]) -> BurstKeeperChoice:
            return BurstKeeperChoice(selected_index=99, reason="oob")

        def assess_framing(self, image_jpeg_b64: str, *, filename: str = "") -> FramingAssessment:
            if filename == raw_sm_bad.name and monkey_fail["b"]:
                raise VLMProviderError("framing outage")
            return super().assess_framing(image_jpeg_b64, filename=filename)

    monkey_fail = {"b": False}
    rep_ok = run_evals.evaluate_dataset(
        ds,
        models=("edge-ok",),
        provider_factory=lambda _m, _u: _EdgeProvider(),
        run_sweeps=False,
    )
    m_ok = rep_ok["models"]["edge-ok"]
    assert m_ok["track_c_variants"]["precision"] == 1.0
    assert m_ok["track_c_variants"]["recall"] == 1.0
    assert m_ok["track_b_quality"]["vlm_calls"] == 1
    assert m_ok["track_b_quality"]["recall"] == 1.0
    assert m_ok["track_a_clutter"]["vlm_error_rate"] <= 1.0
    assert m_ok["track_d_bursts"]["vlm_error_rate"] == 1.0
    assert m_ok["track_d_bursts"]["vlm_fallback_agreement"] == 1.0
    assert m_ok["track_e_approx"]["video_keyframe_success_rate"] == 1.0

    monkey_fail["b"] = True
    rep_err = run_evals.evaluate_dataset(
        ds,
        models=("edge-err",),
        provider_factory=lambda _m, _u: _EdgeProvider(),
        run_sweeps=False,
    )
    assert rep_err["models"]["edge-err"]["track_b_quality"]["vlm_error_rate"] == 1.0
