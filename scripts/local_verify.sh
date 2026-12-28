#!/usr/bin/env bash
set -euo pipefail

echo "==> Host & native APFS/macOS binary checks"
uname -a
exiftool -ver
ffmpeg -version | head -n 1
ffprobe -version | head -n 1

echo "==> Formatting check (ruff format)"
uv run ruff format --check src tests scripts

echo "==> Lint check (ruff check)"
uv run ruff check src tests scripts

echo "==> Static type check (mypy --strict)"
uv run mypy --strict src

echo "==> Full test suite on local macOS/APFS (pytest)"
uv run pytest -q

echo "==> Privacy & secret guard"
python3 scripts/privacy_check.py
if command -v gitleaks >/dev/null 2>&1; then
  gitleaks detect --no-banner --redact
fi

echo "==> Local verification gate passed."
