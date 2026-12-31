#!/usr/bin/env bash
# Phase 0 environment probe for ne-asr.
# Prints session type, injection tool availability, group memberships,
# uinput/evdev access, and PortAudio device visibility.
set -u

section() { printf '\n=== %s ===\n' "$1"; }

section "System"
. /etc/os-release 2>/dev/null || true
printf 'OS: %s\n' "${PRETTY_NAME:-unknown}"
printf 'Kernel: %s\n' "$(uname -srm)"
printf 'Python: %s\n' "$(python3 --version 2>&1 || echo 'python3 missing')"

section "Session"
printf 'XDG_SESSION_TYPE=%s\n' "${XDG_SESSION_TYPE:-<unset>}"
printf 'WAYLAND_DISPLAY=%s\n' "${WAYLAND_DISPLAY:-<unset>}"
printf 'DISPLAY=%s\n' "${DISPLAY:-<unset>}"
printf 'XDG_CURRENT_DESKTOP=%s\n' "${XDG_CURRENT_DESKTOP:-<unset>}"
printf 'XDG_RUNTIME_DIR=%s\n' "${XDG_RUNTIME_DIR:-<unset>}"

section "Injection tools"
for cmd in xdotool xclip xsel wl-copy wl-paste ydotool wtype; do
  if command -v "$cmd" >/dev/null 2>&1; then
    printf '%-10s %s\n' "$cmd" "$(command -v "$cmd")"
  else
    printf '%-10s MISSING\n' "$cmd"
  fi
done

section "Groups"
groups
if id -nG | tr ' ' '\n' | grep -qx input; then
  echo "input group: YES"
else
  echo "input group: NO (evdev hotkey fallback needs it)"
fi

section "Kernel input devices"
for dev in /dev/uinput /dev/input; do
  if [ -e "$dev" ]; then
    ls -ld "$dev"
  else
    printf '%s: MISSING\n' "$dev"
  fi
done
if [ -d /dev/input ]; then
  echo "/dev/input readable entries:"
  find /dev/input -maxdepth 1 -type c -readable 2>/dev/null | sort || true
fi
if command -v ydotool >/dev/null 2>&1; then
  if pgrep -x ydotoold >/dev/null 2>&1; then
    echo "ydotoold: RUNNING"
  else
    echo "ydotoold: NOT RUNNING"
  fi
fi

section "Python audio/ASR deps"
python3 - <<'PY'
import importlib.util
for mod in ("sounddevice", "numpy", "faster_whisper", "ctranslate2", "pynput", "evdev", "pystray"):
    print(f"{mod + ':':16} {'installed' if importlib.util.find_spec(mod) else 'MISSING'}")
PY

section "PortAudio (sounddevice.query_devices())"
python3 - <<'PY'
try:
    import sounddevice as sd
except Exception as exc:
    print(f"sounddevice not importable: {exc}")
    print("Fix: sudo apt install -y libportaudio2 && pip install sounddevice")
else:
    try:
        print(sd.query_devices())
    except Exception as exc:
        print(f"PortAudio query failed: {exc}")
        print("Fix: sudo apt install -y libportaudio2")
PY
