"""Scaled 2,000-file NFR-1 CI sanity benchmark catching O(N^2) regressions early (EVALS §3)."""

from __future__ import annotations

import resource
import sys
import time
from pathlib import Path

from scripts.gen_synthetic_archive import generate_synthetic_archive

from photo_library_agent.core import PhotoLibraryCore
from tests.fixtures.synthetic import make_workspace_config


def test_nfr1_scaled_2k_initial_and_incremental_index_under_10s(tmp_path: Path) -> None:
    cfg = make_workspace_config(tmp_path, batch_tz="+02:00")
    summary = generate_synthetic_archive(cfg.archive_root, count=2000)
    assert summary["total_media"] == 2000
    assert (cfg.archive_root / "2008" / "2008 (0001).jpg").exists()

    with PhotoLibraryCore(cfg) as core:
        t0 = time.monotonic()
        stats1 = core.index_archive()
        init_elapsed = time.monotonic() - t0

        assert stats1.total_files == 2000
        assert stats1.corrupt_logged == summary["corrupted"]
        assert stats1.new_indexed + stats1.corrupt_logged == 2000
        # 2,000 files with chunked ExifTool + Pillow pixel_hash completes well under 30s
        assert init_elapsed < 30.0
        assert core.db.get_folder_cursor("2008") is not None

        # Incremental rescan across 2,000 unchanged files MUST clear < 10s (catching O(N^2) drift)
        t1 = time.monotonic()
        stats2 = core.index_archive()
        inc_elapsed = time.monotonic() - t1

        assert stats2.total_files == 2000
        assert stats2.skipped_unchanged == 2000
        assert stats2.new_indexed == 0
        assert inc_elapsed < 10.0

        rss_raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        rss_bytes = rss_raw if sys.platform == "darwin" else rss_raw * 1024
        assert rss_bytes < int(1.5 * 1024 * 1024 * 1024)

        # M1.2 pHash backfill over 2,000 items exercises shared open_decode_pool() (>8 files)
        stats_bf = core.index_archive(backfill_phash=True)
        assert stats_bf.total_files == 2000
        stats_bf_inc = core.index_archive(backfill_phash=True)
        assert stats_bf_inc.skipped_unchanged == 2000
        assert stats_bf_inc.new_indexed == 0
