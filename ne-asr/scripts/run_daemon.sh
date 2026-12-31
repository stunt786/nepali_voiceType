#!/usr/bin/env bash
# Start the asr-daemon (microphone + VAD + faster-whisper) using the repo venv.
# Usage: scripts/run_daemon.sh [--port 8765] [--verbose]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${NE_ASR_PYTHON:-$ROOT/.venv/bin/python}"

if [ ! -x "$PY" ]; then
  echo "error: Python interpreter not found at $PY" >&2
  echo "Create the virtualenv and install the project first:" >&2
  echo "  cd \"$ROOT\"" >&2
  echo "  python3 -m venv .venv" >&2
  echo "  .venv/bin/python -m pip install -e '.[dev,x11,evdev,tray]'" >&2
  exit 1
fi

exec "$PY" -m ne_asr.daemon "$@"
