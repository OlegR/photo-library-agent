"""Unit tests for GuardrailsPolicy (root non-overlap, flock, StalenessGuard, sandbox)."""

from __future__ import annotations

import json
import math
import socket
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from photo_library_agent.config import RuntimeConfig, resolve_loopback_http_target
from photo_library_agent.contracts import (
    CleanupAction,
    DryRunPlan,
    PlannedAction,
    PreferenceRecord,
    ScopedFileSnapshot,
    normalize_nfc_casefold,
)
from photo_library_agent.core import PhotoLibraryCore
from photo_library_agent.db import LibraryDB
from photo_library_agent.guardrails import (
    CLAMP_BOUNDS,
    DEFAULT_PREFERENCES,
    GuardrailsPolicy,
    LockBusyError,
    PlanStaleError,
    PolicyError,
)


def test_roots_non_overlap_rejects_equal_nested_and_symlinks(tmp_path: Path) -> None:
    arc = tmp_path / "archive"
    stg = tmp_path / "staging"
    dat = tmp_path / "data"
    arc.mkdir()
    stg.mkdir()
    dat.mkdir()

    # Equal / nested
    with pytest.raises(PolicyError):
        GuardrailsPolicy(RuntimeConfig(archive_root=arc, staging_root=arc, data_dir=dat))
    with pytest.raises(PolicyError):
        GuardrailsPolicy(RuntimeConfig(archive_root=arc, staging_root=arc / "sub", data_dir=dat))
    with pytest.raises(PolicyError):
        GuardrailsPolicy(RuntimeConfig(archive_root=stg / "sub", staging_root=stg, data_dir=dat))
    with pytest.raises(PolicyError):
        GuardrailsPolicy(RuntimeConfig(archive_root=arc, staging_root=stg, data_dir=arc / "db"))

    # Data dir inside staging folders (including .tmp_staging) or equal staging_root
    for forbidden in (
        stg,
        stg / "_inbox",
        stg / "_needs_date",
        stg / "_review",
        stg / ".tmp_staging",
    ):
        with pytest.raises(PolicyError):
            GuardrailsPolicy(RuntimeConfig(archive_root=arc, staging_root=stg, data_dir=forbidden))

    # Symlink nesting (both logical and symlink target directions)
    link_to_arc = stg / "arc_link"
    link_to_arc.symlink_to(arc)
    with pytest.raises(PolicyError):
        GuardrailsPolicy(
            RuntimeConfig(archive_root=link_to_arc / "nested", staging_root=stg, data_dir=dat)
        )
    stg_alias = tmp_path / "stg_alias"
    stg_alias.symlink_to(arc / "sub_target")
    with pytest.raises(PolicyError):
        GuardrailsPolicy(RuntimeConfig(archive_root=arc, staging_root=stg_alias, data_dir=dat))


def test_flock_blocks_concurrent_acquisition(tmp_path: Path) -> None:
    cfg = RuntimeConfig(
        archive_root=tmp_path / "archive",
        staging_root=tmp_path / "staging",
        data_dir=tmp_path / "data",
    )
    g1 = GuardrailsPolicy(cfg)
    g2 = GuardrailsPolicy(cfg)

    with g1.acquire_flock(), pytest.raises(LockBusyError), g2.acquire_flock():
        pass

    with g2.acquire_flock():
        pass


def _make_plan(
    *,
    cfg: RuntimeConfig,
    db: LibraryDB,
    inbox_file: Path,
    target_file: Path,
    xmp_target_file: Path | None = None,
    ttl_delta: timedelta = timedelta(hours=24),
    mode: str = "INBOX",
    needs_date_files: list[Path] | None = None,
) -> DryRunPlan:
    now = datetime.now(UTC)
    scope: list[ScopedFileSnapshot] = []
    if mode == "INBOX":
        st = inbox_file.stat()
        scope.append(
            ScopedFileSnapshot(
                path=str(inbox_file),
                normalized_key=normalize_nfc_casefold(str(inbox_file)),
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                scope_root="inbox",
            )
        )
    for nd in needs_date_files or []:
        st = nd.stat()
        scope.append(
            ScopedFileSnapshot(
                path=str(nd),
                normalized_key=normalize_nfc_casefold(str(nd)),
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                scope_root="needs_date",
            )
        )

    plan = DryRunPlan(
        plan_token=str(uuid.uuid4()),
        created_at=now,
        expires_at=now + ttl_delta,
        index_version=db.get_index_metadata().index_version,
        mode="INBOX" if mode == "INBOX" else "NEEDS_DATE_REENTRY",
        source_scope=scope,
        archive_actions=[
            PlannedAction(
                item_id=str(uuid.uuid4()),
                item_type="MEDIA",
                source_path=str(inbox_file),
                current_path=str(
                    inbox_file if mode == "INBOX" else (needs_date_files or [inbox_file])[0]
                ),
                target_path=str(target_file),
                xmp_target_path=str(xmp_target_file) if xmp_target_file else None,
                planned_action="ARCHIVE",
                original_sha256="a" * 64,
                file_size=10,
            )
        ],
    )
    db.save_dry_run_plan(plan)
    return plan


def test_staleness_guard_ignores_ds_store_and_detects_drift_ttl_and_existing_dst(
    tmp_path: Path,
) -> None:
    cfg = RuntimeConfig(
        archive_root=tmp_path / "archive",
        staging_root=tmp_path / "staging",
        data_dir=tmp_path / "data",
    )
    cfg.inbox_dir.mkdir(parents=True)
    cfg.needs_date_dir.mkdir(parents=True)
    cfg.archive_root.mkdir(parents=True)

    f1 = cfg.inbox_dir / "IMG_001.jpg"
    f1.write_bytes(b"hello")
    dst1 = cfg.archive_root / "2026" / "IMG_001.jpg"

    guard = GuardrailsPolicy(cfg)
    with LibraryDB(cfg.db_path) as db:
        # 1. OS junk added after planning MUST NOT trigger staleness
        plan1 = _make_plan(cfg=cfg, db=db, inbox_file=f1, target_file=dst1)
        (cfg.inbox_dir / ".DS_Store").write_bytes(b"junk")
        (cfg.inbox_dir / "._IMG_001.jpg").write_bytes(b"appledouble")
        locked = guard.verify_and_lock_plan(db, plan1.plan_token)
        assert locked.plan_token == plan1.plan_token

        with pytest.raises(PlanStaleError):
            guard.verify_and_lock_plan(db, plan1.plan_token)

        # 2. Expired TTL fails and marks EXPIRED
        plan2 = _make_plan(
            cfg=cfg, db=db, inbox_file=f1, target_file=dst1, ttl_delta=timedelta(seconds=-5)
        )
        with pytest.raises(PlanStaleError):
            guard.verify_and_lock_plan(db, plan2.plan_token)
        rec2 = db.get_dry_run_plan(plan2.plan_token)
        assert rec2 is not None and rec2.status == "EXPIRED"

        # 3. index_version drift aborts plan
        plan3 = _make_plan(cfg=cfg, db=db, inbox_file=f1, target_file=dst1)
        db.increment_index_version()
        with pytest.raises(PlanStaleError):
            guard.verify_and_lock_plan(db, plan3.plan_token)
        rec3 = db.get_dry_run_plan(plan3.plan_token)
        assert rec3 is not None and rec3.status == "ABORTED"

        # 4. Existing media OR xmp target destination (DEC-037) aborts plan
        dst2 = cfg.archive_root / "2026" / "exists.jpg"
        dst2.parent.mkdir(parents=True, exist_ok=True)
        dst2.write_bytes(b"occupied")
        plan4 = _make_plan(cfg=cfg, db=db, inbox_file=f1, target_file=dst2)
        with pytest.raises(PlanStaleError):
            guard.verify_and_lock_plan(db, plan4.plan_token)

        xmp_occupied = cfg.archive_root / "2026" / "free.jpg.xmp"
        xmp_occupied.write_text("occupied", encoding="utf-8")
        plan4b = _make_plan(
            cfg=cfg,
            db=db,
            inbox_file=f1,
            target_file=cfg.archive_root / "2026" / "free.jpg",
            xmp_target_file=xmp_occupied,
        )
        with pytest.raises(PlanStaleError):
            guard.verify_and_lock_plan(db, plan4b.plan_token)

        # 5. Source file modification triggers source_scope drift
        plan5 = _make_plan(cfg=cfg, db=db, inbox_file=f1, target_file=dst1)
        f1.write_bytes(b"modified-payload")
        with pytest.raises(PlanStaleError):
            guard.verify_and_lock_plan(db, plan5.plan_token)


def test_needs_date_reentry_and_symlink_and_forged_plan_protection(tmp_path: Path) -> None:
    cfg = RuntimeConfig(
        archive_root=tmp_path / "archive",
        staging_root=tmp_path / "staging",
        data_dir=tmp_path / "data",
    )
    cfg.inbox_dir.mkdir(parents=True)
    cfg.needs_date_dir.mkdir(parents=True)
    nd_file = cfg.needs_date_dir / "pending.jpg"
    nd_file.write_bytes(b"nd")
    dst = cfg.archive_root / "2026" / "pending.jpg"

    # Symlink (even broken) inside _inbox/ must be ignored safely without crash
    (cfg.inbox_dir / "broken_link.jpg").symlink_to(tmp_path / "nonexistent.jpg")

    guard = GuardrailsPolicy(cfg)
    assert guard.scan_scope_snapshot("INBOX") == []

    # Missing selected _needs_date path fails immediately
    with pytest.raises(PolicyError):
        guard.scan_scope_snapshot("NEEDS_DATE_REENTRY", [cfg.needs_date_dir / "missing.jpg"])

    with LibraryDB(cfg.db_path) as db:
        plan = _make_plan(
            cfg=cfg,
            db=db,
            inbox_file=cfg.inbox_dir / "pending.jpg",
            target_file=dst,
            mode="NEEDS_DATE_REENTRY",
            needs_date_files=[nd_file],
        )
        # Adding files in _inbox/ must NOT invalidate NEEDS_DATE_REENTRY plan (DEC-053)
        (cfg.inbox_dir / "unrelated_new.jpg").write_bytes(b"new")
        locked = guard.verify_and_lock_plan(db, plan.plan_token)
        assert locked.plan_token == plan.plan_token

        # Forged target escaping archive_root is rejected by _verify_plan_sandbox_paths
        forged_plan = _make_plan(
            cfg=cfg,
            db=db,
            inbox_file=cfg.inbox_dir / "pending.jpg",
            target_file=tmp_path / "outside.jpg",
            mode="NEEDS_DATE_REENTRY",
            needs_date_files=[nd_file],
        )
        with pytest.raises(PolicyError, match="sandbox"):
            guard.verify_and_lock_plan(db, forged_plan.plan_token)

        # SEC-002: Tampered DB dry_run_plans JSON (forged token, cleanup, ARCHIVE current_path)
        good_f = cfg.inbox_dir / "good.jpg"
        good_f.write_bytes(b"ok")
        tamper_plan = _make_plan(
            cfg=cfg, db=db, inbox_file=good_f, target_file=cfg.archive_root / "2026" / "good.jpg"
        )
        payload = json.loads(tamper_plan.model_dump_json())
        payload["plan_token"] = "wrong-token"
        with db.transaction():
            db.conn.execute(
                "UPDATE dry_run_plans SET plan_payload_json = ? WHERE plan_token = ?",
                (json.dumps(payload), tamper_plan.plan_token),
            )
        with pytest.raises(PolicyError, match="Tampered DryRunPlan payload headers"):
            guard.verify_and_lock_plan(db, tamper_plan.plan_token)

        p_clean = _make_plan(
            cfg=cfg, db=db, inbox_file=good_f, target_file=cfg.archive_root / "2026" / "g2.jpg"
        )
        p_clean.cleanup_actions.append(CleanupAction(path=str(good_f)))
        with db.transaction():
            db.conn.execute(
                "UPDATE dry_run_plans SET plan_payload_json = ? WHERE plan_token = ?",
                (p_clean.model_dump_json(), p_clean.plan_token),
            )
        with pytest.raises(PolicyError, match="cleanup action"):
            guard.verify_and_lock_plan(db, p_clean.plan_token)

        p_cur = _make_plan(
            cfg=cfg, db=db, inbox_file=good_f, target_file=cfg.archive_root / "2026" / "g3.jpg"
        )
        cur_payload = json.loads(p_cur.model_dump_json())
        cur_payload["archive_actions"][0]["current_path"] = str(cfg.archive_root / "stolen.jpg")
        with db.transaction():
            db.conn.execute(
                "UPDATE dry_run_plans SET plan_payload_json = ? WHERE plan_token = ?",
                (json.dumps(cur_payload), p_cur.plan_token),
            )
        with pytest.raises(PolicyError, match="sandbox"):
            guard.verify_and_lock_plan(db, p_cur.plan_token)


def test_sec003_symlink_subdir_and_sec004_privacy_check_cyrillic_and_windows_paths(
    tmp_path: Path,
) -> None:
    # SEC-003: symlinked _inbox subdir fails GuardrailsPolicy validation
    cfg = RuntimeConfig(
        archive_root=tmp_path / "archive",
        staging_root=tmp_path / "staging",
        data_dir=tmp_path / "data",
    )
    (tmp_path / "escape_dir").mkdir()
    cfg.staging_root.mkdir(parents=True)
    cfg.inbox_dir.symlink_to(tmp_path / "escape_dir")
    with pytest.raises(PolicyError, match="symlink"):
        GuardrailsPolicy(cfg)

    # SEC-004: privacy_check.py handles non-ASCII Cyrillic paths (-z) and Windows C:\Users\ paths
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "scripts" / "privacy_check.py"
    fake_repo = tmp_path / "fake_repo"
    fake_repo.mkdir()
    subprocess.run(["git", "init"], cwd=fake_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=fake_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=fake_repo,
        check=True,
        capture_output=True,
    )
    win_doc = fake_repo / "01 Січень_note.md"
    fake_leak = "Leaked path: C:\\Users\\Alice\\Photos\\x.jpg\n"  # privacy-guard: ignore
    win_doc.write_text(fake_leak, encoding="utf-8")
    cyr_media = fake_repo / "01 Січень" / "фото.jpg"
    cyr_media.parent.mkdir(parents=True)
    cyr_media.write_bytes(b"fake-jpg")
    subprocess.run(["git", "add", "."], cwd=fake_repo, check=True, capture_output=True)

    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=fake_repo,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert "local_user_path" in proc.stderr
    assert "01 Січень/фото.jpg" in proc.stderr


def test_preference_clamps_validation_and_corrupted_db_recovery(tmp_path: Path) -> None:
    cfg = RuntimeConfig(
        archive_root=tmp_path / "archive",
        staging_root=tmp_path / "staging",
        data_dir=tmp_path / "data",
        vlm_enabled=False,
    )
    cfg.archive_root.mkdir()
    cfg.staging_root.mkdir()

    # Exact bounds pass write validation; out-of-bounds/NaN/bool/unknown keys fail fast.
    for key, (lo, hi) in CLAMP_BOUNDS.items():
        assert GuardrailsPolicy.validate_preference_write(key, lo) == (key, lo)
        assert GuardrailsPolicy.validate_preference_write(key, hi) == (key, hi)
        with pytest.raises(PolicyError):
            GuardrailsPolicy.validate_preference_write(key, lo - 0.01)
        with pytest.raises(PolicyError):
            GuardrailsPolicy.validate_preference_write(key, hi + 0.01)
        with pytest.raises(PolicyError):
            GuardrailsPolicy.validate_preference_write(key, math.nan)
        with pytest.raises(PolicyError):
            GuardrailsPolicy.validate_preference_write(key, True)  # type: ignore[arg-type]

    with pytest.raises(PolicyError):
        GuardrailsPolicy.validate_preference_write("unknown_threshold", 0.5)

    # Corrupted SQLite preference_memory rows are defensively clamped by Guardrails & core.
    with LibraryDB(cfg.db_path) as db, db.transaction() as conn:
        conn.executemany(
            "INSERT INTO preference_memory (key, value, updated_at, updated_by) "
            "VALUES (?, ?, ?, ?)",
            [
                ("blur_laplacian_threshold", 9999.0, "2026-12-01T00:00:00Z", "cli"),
                ("exposure_clip_ratio", 0.01, "2026-12-01T00:00:00Z", "cli"),
                (
                    "variant_similarity_threshold",
                    0.99,
                    "2026-12-01T00:00:00Z",
                    "agent_confirmed",
                ),
                ("burst_similarity_threshold", float("inf"), "2026-12-01T00:00:00Z", "cli"),
            ],
        )
    with PhotoLibraryCore(cfg) as core:
        snap = core.get_preferences()
        assert snap.blur_laplacian_threshold == 250.0
        assert snap.exposure_clip_ratio == 0.70
        assert snap.variant_similarity_threshold == 0.96
        assert snap.burst_similarity_threshold == DEFAULT_PREFERENCES["burst_similarity_threshold"]

    resolved_nan = GuardrailsPolicy.resolve_preference_snapshot(
        [
            PreferenceRecord(key="blur_laplacian_threshold", value=math.nan, updated_by="cli"),
            PreferenceRecord(key="exposure_clip_ratio", value=0.91, updated_by="agent_confirmed"),
        ]
    )
    assert resolved_nan.blur_laplacian_threshold == DEFAULT_PREFERENCES["blur_laplacian_threshold"]
    assert resolved_nan.exposure_clip_ratio == pytest.approx(0.91)


def test_loopback_vlm_url_allowlist_and_dns_rebinding_protection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert GuardrailsPolicy.validate_loopback_vlm_url("http://127.0.0.1:11434/") == (
        "http://127.0.0.1:11434"
    )
    assert GuardrailsPolicy.validate_loopback_vlm_url("http://[::1]:11434/") == "http://[::1]:11434"
    assert GuardrailsPolicy.validate_loopback_vlm_url("http://localhost:11434").startswith(
        "http://localhost:11434"
    )

    for bad_url in (
        "",
        "https://127.0.0.1:11434",
        "http://0.0.0.0:11434",
        "http://192.0.2.25:11434",
        "http://user:pass@127.0.0.1:11434",
        "http://127.0.0.1:11434?x=1",
        "http://ollama.example.com:11434",
    ):
        with pytest.raises(PolicyError):
            GuardrailsPolicy.validate_loopback_vlm_url(bad_url)
        with pytest.raises(PolicyError):
            RuntimeConfig(
                archive_root=tmp_path / "arc",
                staging_root=tmp_path / "stg",
                data_dir=tmp_path / "dat",
                vlm_base_url=bad_url,
            )

    # DNS resolution returning external IP for localhost fails closed.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.51.100.9", 11434))],
    )
    with pytest.raises(PolicyError, match="non-loopback"):
        GuardrailsPolicy.validate_loopback_vlm_url("http://localhost:11434")

    # Pinned literal loopback resolution removes dual getaddrinfo DNS rebinding TOCTOU (SEC-004).
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 11434))],
    )
    connect_base, host_hdr = resolve_loopback_http_target("http://localhost:11434")
    assert connect_base == "http://127.0.0.1:11434"
    assert host_hdr == "localhost:11434"

    # Legacy SQLite DB without CHECK constraints tampering keys/types must not crash core.
    tamper_db = tmp_path / "tampered.db"
    with LibraryDB(tamper_db) as tdb, tdb.transaction() as conn:
        conn.execute("DROP TABLE preference_memory")
        conn.execute(
            "CREATE TABLE preference_memory ("
            "key TEXT PRIMARY KEY, value REAL NOT NULL, updated_at TEXT NOT NULL, updated_by TEXT)"
        )
        conn.execute(
            "INSERT INTO preference_memory VALUES (?, ?, ?, ?)",
            ("evil_unknown_key", 12.0, "2026-12-01T00:00:00Z", "hacker"),
        )
        conn.execute(
            "INSERT INTO preference_memory VALUES (?, ?, ?, ?)",
            ("blur_laplacian_threshold", "not_a_number", "2026-12-01T00:00:00Z", "cli"),
        )
        conn.execute(
            "INSERT INTO preference_memory VALUES (?, ?, ?, ?)",
            ("exposure_clip_ratio", 0.92, "2026-12-01T00:00:00Z", "unknown_actor"),
        )
    tamper_cfg = RuntimeConfig(
        archive_root=tmp_path / "arc_t",
        staging_root=tmp_path / "stg_t",
        data_dir=tmp_path / "dat_t",
        vlm_enabled=False,
    )
    tamper_cfg.archive_root.mkdir()
    tamper_cfg.staging_root.mkdir()
    tamper_cfg.data_dir.mkdir()
    tamper_db.replace(tamper_cfg.db_path)
    with PhotoLibraryCore(tamper_cfg) as core:
        prefs = core.get_preferences()
        assert prefs.blur_laplacian_threshold == DEFAULT_PREFERENCES["blur_laplacian_threshold"]
        assert prefs.exposure_clip_ratio == pytest.approx(0.92)
