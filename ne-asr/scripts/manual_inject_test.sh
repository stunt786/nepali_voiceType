#!/usr/bin/env bash
# Phase 3 manual injection check.
# Gives you 5 seconds to focus a text field, then injects a mixed-script
# transcript with the backend selected for this session (Wayland or X11).
#
# Usage: scripts/manual_inject_test.sh ["text to inject"]
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${NE_ASR_PYTHON:-$ROOT/.venv/bin/python}"
TEXT="${1:-नमस्ते hello world}"

if [ ! -x "$PY" ]; then
  echo "error: Python interpreter not found at $PY" >&2
  echo "Create the venv and install the project first (see README.md)." >&2
  exit 1
fi

echo "Focus a text field in 5 seconds..."
sleep 5

PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}" "$PY" - "$TEXT" <<'PY'
import logging
import sys

from ne_asr.inject import InjectorUnavailable, create_injector

text = sys.argv[1]
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

try:
    injector = create_injector()
except InjectorUnavailable as exc:
    print(f"FAIL: {exc}")
    sys.exit(1)

available, reason = injector.is_available()
if not available:
    print(f"FAIL: backend {injector.name} is not ready: {reason}")
    sys.exit(1)

ok = injector.inject(text)
if ok:
    print("PASS: injection command completed.")
    print(f"PASS check: the focused field should now contain: {text}")
    print("If nothing appeared, or the wrong shortcut was used (e.g. terminal on Wayland):")
    print("  - Terminal on Wayland: re-run with NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v")
    print("  - X11 paste blocked:   re-run with NE_ASR_X11_FORCE_TYPE=1")
    print("  - Check docs/WAYLAND_NOTES.md and the warnings above.")
    sys.exit(0)

print("FAIL: injection did not complete.")
print("Read the messages above for the exact apt/socket/daemon fix, then re-run.")
sys.exit(1)
PY
