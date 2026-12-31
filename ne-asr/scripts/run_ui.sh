#!/usr/bin/env bash
# Start the GTK4 desktop control panel using the repo venv.
# It auto-starts asr-daemon if one is not already listening on 127.0.0.1:8765.
# Requirements: sudo apt install -y python3-gi gir1.2-gtk-4.0
# Usage: scripts/run_ui.sh [--port 8765] [--verbose]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${NE_ASR_PYTHON:-$ROOT/.venv/bin/python}"

if [ ! -x "$PY" ]; then
  echo "error: Python interpreter not found at $PY" >&2
  echo "Create the virtualenv and install the project first:" >&2
  echo "  cd \"$ROOT\"" >&2
  echo "  python3 -m venv .venv" >&2
  echo "  .venv/bin/python -m pip install -e '.[dev,x11,evdev,tray]'" >&2
  echo "  sudo apt install -y python3-gi gir1.2-gtk-4.0" >&2
  exit 1
fi

exec "$PY" -m ne_asr.ui "$@"
