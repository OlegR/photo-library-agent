#!/usr/bin/env python3
"""Public-repository privacy, media, database, and secret guard.

Checks tracked/untracked (or staged index) Git files for:
1. Forbidden personal artifacts (media files, sidecars, SQLite DB/WAL, .env, locks, symlinks).
2. High-signal secrets/tokens/private keys, local user paths, emails, phones, LAN IPs, GPS.

Exit code 0 = clean; non-zero = blocked leak risk.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

BLOCKED_EXTENSIONS: frozenset[str] = frozenset(
    {
        # Phase 1 photos & videos
        ".jpg",
        ".jpeg",
        ".heic",
        ".heif",
        ".png",
        ".tiff",
        ".tif",
        ".cr2",
        ".nef",
        ".arw",
        ".dng",
        ".mov",
        ".mp4",
        ".avi",
        ".m4v",
        ".3gp",
        ".mpg",
        ".mpeg",
        # Excluded / other media formats
        ".webp",
        ".gif",
        ".mts",
        ".m2ts",
        ".mkv",
        ".wmv",
        ".raf",
        ".orf",
        ".rw2",
        ".pef",
        ".cr3",
        # Sidecars, archives & local DB / log / key files
        ".xmp",
        ".aae",
        ".db",
        ".db-wal",
        ".db-shm",
        ".db-journal",
        ".sqlite",
        ".sqlite-wal",
        ".sqlite-shm",
        ".sqlite3",
        ".sqlite3-wal",
        ".sqlite3-shm",
        ".log",
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".kdbx",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".dmg",
    }
)

BLOCKED_PATH_PARTS: frozenset[str] = frozenset(
    {
        "sandbox",
        "photo_sandbox",
        ".tmp_staging",
        ".venv",
        "venv",
        "env",
        ".ds_store",
        ".appledouble",
        "thumbs.db",
        ".agent.lock",
        "id_rsa",
        "id_ed25519",
        ".netrc",
        "credentials.json",
        "profile.json",
    }
)

_IGNORE_MARKER_RE = re.compile(r"#\s*privacy-guard:\s*ignore\b")

# Check secret & PII patterns per line unless line carries "# privacy-guard: ignore"
CONTENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "secret_token",
        re.compile(
            r"(?:"
            r"AIza[0-9A-Za-z_-]{35}"
            r"|sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}"
            r"|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36}"
            r"|github_pat_[A-Za-z0-9_]{22,}"
            r"|AKIA[0-9A-Z]{16}"
            r"|ASIA[0-9A-Z]{16}"
            r"|xox[baprs]-[0-9A-Za-z-]+"
            r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
            r"|-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP |ENCRYPTED )?PRIVATE KEY-----"
            r")"
        ),
    ),
    (
        "hardcoded_password_assignment",
        re.compile(
            r"""(?:api_key|secret_key|access_token|client_secret|password|passwd|db_pass)\s*[:=]\s*["'][^"'<>\s]{6,}["']""",
            re.IGNORECASE,
        ),
    ),
    (
        "local_user_path",
        re.compile(
            r"(?:/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+|(?i:C:[\\/]+Users[\\/]+[A-Za-z0-9._-]+))"
        ),
    ),
    (
        "email_address",
        re.compile(
            r"\b[A-Za-z0-9._%+-]+@(?!example\.com\b|example\.org\b|users\.noreply\.github\.com\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
        ),
    ),
    (
        "phone_number",
        re.compile(
            r"(?<!\d)(?:"
            r"\+380[\s-]?\(?\d{2}\)?[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}"
            r"|\+\d{1,3}[\s-]?\(?\d{2,3}\)?[\s-]\d{3}[\s-]\d{2,4}[\s-]\d{2,4}"
            r")(?!\d)"
        ),
    ),
    (
        "private_lan_ip",
        re.compile(
            r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
        ),
    ),
    (
        "gps_coordinates",
        re.compile(r"(?<![\dA-Za-z_])-?\d{1,2}\.\d{5,},\s*-?\d{1,3}\.\d{5,}(?!\d)"),
    ),
    (
        "embedded_base64_image",
        re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]{64,}"),
    ),
]


def _split_nul_paths(raw: bytes) -> list[str]:
    return [p.decode("utf-8", errors="surrogateescape") for p in raw.split(b"\0") if p]


def list_target_files(staged_only: bool) -> list[str]:
    if staged_only:
        cmd = [
            "git",
            "-c",
            "core.quotePath=false",
            "diff",
            "--cached",
            "--name-only",
            "-z",
            "--diff-filter=ACMR",
        ]
        return _split_nul_paths(subprocess.check_output(cmd))
    tracked = _split_nul_paths(
        subprocess.check_output(["git", "-c", "core.quotePath=false", "ls-files", "-z"])
    )
    untracked = _split_nul_paths(
        subprocess.check_output(
            [
                "git",
                "-c",
                "core.quotePath=false",
                "ls-files",
                "--others",
                "--exclude-standard",
                "-z",
            ]
        )
    )
    return sorted({f for f in (*tracked, *untracked) if f})


def _staged_symlink_paths() -> set[str]:
    raw = subprocess.check_output(
        ["git", "-c", "core.quotePath=false", "ls-files", "--stage", "-z"]
    )
    symlinks: set[str] = set()
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        if entry.startswith(b"120000 "):
            parts = entry.split(b"\t", 1)
            if len(parts) == 2:
                symlinks.add(parts[1].decode("utf-8", errors="surrogateescape"))
    return symlinks


def _read_target_bytes(rel_path: str, *, staged_only: bool, symlinks: set[str]) -> bytes | None:
    if rel_path in symlinks:
        raise ValueError("tracked symlink forbidden in public repository")
    if staged_only:
        return subprocess.check_output(["git", "cat-file", "-p", f":{rel_path}"])
    fp = pathlib.Path(rel_path)
    if fp.is_symlink():
        raise ValueError("symlink forbidden in public repository")
    if not fp.is_file():
        return None
    return fp.read_bytes()


def check_path(rel_path: str) -> str | None:
    p = pathlib.PurePosixPath(rel_path.replace("\\", "/"))
    parts_low = [part.lower() for part in p.parts]
    for part in parts_low:
        if part in BLOCKED_PATH_PARTS or part.startswith("._"):
            return f"blocked path/file segment '{part}'"
        if part.startswith(".__agent_") and part.endswith(".partial"):
            return "blocked temp transfer artifact"
        if (part == ".env" or part.startswith(".env.")) and part != ".env.example":
            return "blocked .env secrets file"
    name_low = p.name.lower()
    for ext in BLOCKED_EXTENSIONS:
        if name_low.endswith(ext):
            return f"blocked file extension '{ext}'"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check repo files for secrets, PII, media, or DB leaks."
    )
    parser.add_argument("--staged", action="store_true", help="Inspect only staged Git files.")
    args = parser.parse_args()

    findings: list[str] = []
    files = list_target_files(staged_only=args.staged)
    symlinks = _staged_symlink_paths()

    for rel in files:
        path_err = check_path(rel)
        if path_err:
            findings.append(f"[PATH] {rel}: {path_err}")
            continue

        try:
            raw = _read_target_bytes(rel, staged_only=args.staged, symlinks=symlinks)
        except ValueError as exc:
            findings.append(f"[SYMLINK] {rel}: {exc}")
            continue

        if raw is None:
            continue
        if b"\x00" in raw:
            findings.append(f"[BINARY] {rel}: unexpected binary file tracked in repo")
            continue

        text = raw.decode("utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), 1):
            if _IGNORE_MARKER_RE.search(line):
                continue
            for kind, pat in CONTENT_PATTERNS:
                m = pat.search(line)
                if m:
                    snippet = m.group(0)
                    if kind == "secret_token":
                        snippet = f"{snippet[:6]}...<redacted>"
                    findings.append(f"[{kind}] {rel}:{line_no}: {snippet}")

    if findings:
        print("PRIVACY/SECURITY GUARD FAILED:", file=sys.stderr)
        for item in findings:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print(f"Privacy/security guard passed ({len(files)} files checked).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
