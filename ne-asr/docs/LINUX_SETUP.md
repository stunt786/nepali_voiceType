# Linux Setup — ne-asr (Ubuntu 26.04 LTS)

This document records the Phase 0 environment probe for the development
machine, the injection backend selected for it, and the exact packages needed
to make the Linux MVP work here.

## 1. Phase 0 environment probe (recorded 2026-12-30)

Command: `bash ne-asr/scripts/dev_env_probe.sh`

```text
=== System ===
OS: Ubuntu 26.04 LTS
Kernel: Linux 7.0.0-48-generic x86_64
Python: Python 3.14.4

=== Session ===
XDG_SESSION_TYPE=wayland
WAYLAND_DISPLAY=wayland-0
DISPLAY=:0
XDG_CURRENT_DESKTOP=ubuntu:GNOME
XDG_RUNTIME_DIR=/run/user/1000

=== Injection tools ===
xdotool    MISSING
xclip      MISSING
xsel       MISSING
wl-copy    MISSING
wl-paste   MISSING
ydotool    MISSING
wtype      MISSING

=== Groups ===
prakash adm cdrom sudo dip plugdev users lpadmin vboxusers ollama docker
input group: NO (evdev hotkey fallback needs it)

=== Kernel input devices ===
crw-rw----+ 1 root root 10, 223 Dec 30 17:20 /dev/uinput
drwxr-xr-x 3 root root 480 Dec 30 17:12 /dev/input
/dev/input readable entries:

=== Python audio/ASR deps ===
sounddevice:     MISSING
numpy:           MISSING
faster_whisper:  MISSING
ctranslate2:     MISSING
pynput:          MISSING
evdev:           MISSING
pystray:         MISSING

=== PortAudio (sounddevice.query_devices()) ===
sounddevice not importable: No module named 'sounddevice'
Fix: sudo apt install -y libportaudio2 && pip install sounddevice
```

Additional checks run during Phase 0:

```text
/dev/uinput ACL:
# file: /dev/uinput
# owner: root
# group: root
user::rw-
user:prakash:rw-
group::---
mask::rw-
other::---
/dev/uinput user-writable: YES
```

Available apt candidates on this machine: `ydotool 1.0.4-3`,
`wl-clipboard 2.2.1-2build1`, `wtype 0.4-3build1`, `xdotool 1:3.20160805.1-5.1build1`,
`xclip 0.13-4build1`, `xsel 1.2.1-1build1`, `libportaudio2 19.7.0+git20260206...`,
`python3-venv 3.14.3-0ubuntu2`, `python3-pip 25.1.1`.

## 2. Findings

- **Desktop session:** GNOME on Wayland (`XDG_SESSION_TYPE=wayland`,
  `WAYLAND_DISPLAY=wayland-0`, `XDG_CURRENT_DESKTOP=ubuntu:GNOME`). XWayland is
  available (`DISPLAY=:0`), so X11 tools can technically run, but native
  Wayland apps do not receive XTest/xdotool key events reliably.
- **No injection or hotkey tools are installed yet.**
- **`/dev/uinput` is currently user-writable** thanks to an explicit ACL for
  `prakash` (`user:prakash:rw-`). The Ubuntu `ydotool` package additionally
  ships `/usr/lib/udev/rules.d/80-uinput.rules`
  (`KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"`).
- **The user is not in the `input` group yet.** `/dev/input/event*` nodes are
  not readable by `prakash`, which blocks the evdev hotkey fallback.
- **`ydotool` on Ubuntu 26.04 is version 1.0.4.** It ships:
  - `/usr/bin/ydotool` and `/usr/bin/ydotoold`
  - user unit `/usr/lib/systemd/user/ydotool.service` (runs `/usr/bin/ydotoold`)
  - the uinput udev rule above.
  Its `key` subcommand takes numeric Linux keycodes (`KEY_LEFTCTRL=29`,
  `KEY_V=47`), not `ctrl+v` names, e.g. `ydotool key 29:1 47:1 47:0 29:0`.
  The client connects to `$XDG_RUNTIME_DIR/.ydotool_socket` unless
  `YDOTOOL_SOCKET` is set.
- **`wtype` is not a reliable primary backend on GNOME.** `wtype` needs the
  `zwp_virtual_keyboard_manager_v1` Wayland protocol, which GNOME/Mutter does
  not expose to regular clients (it is supported by wlroots-based compositors
  such as Sway/Hyprland). It stays installed only as an optional probe /
  alternative for non-GNOME Wayland sessions.
- **Python 3.14.4** with `venv` + `ensurepip` is available. No ASR/audio
  packages are installed yet, and the PortAudio shared library is not available
  to Python yet (`libportaudio2` is not installed).
- **Audio stack:** Ubuntu 26.04 desktop uses PipeWire with PulseAudio
  compatibility; `sounddevice` (PortAudio) works through it once
  `libportaudio2` is installed.

## 3. Chosen backend for THIS machine

### Injection: `inject/linux_wayland.py` (primary)

- Session detection: `XDG_SESSION_TYPE=wayland` → Wayland backend.
- Clipboard set/restore: `wl-copy` / `wl-paste` from `wl-clipboard`.
- Paste keystroke: `ydotool key 29:1 47:1 47:0 29:0` (Ctrl+V) through the
  `ydotoold` user service.
- Fallback `wtype` is tried only when installed and paste fails; it is not
  expected to work on GNOME (`zwp_virtual_keyboard_manager_v1` is unavailable).
- `ydotool type` was probed and **rejected** as a fallback: on ydotool 1.0.4 it
  silently drops characters it cannot map (`"नमस्ते hello 123"` arrived as
  `" hello 123"` in a GTK entry). Devanagari text therefore needs clipboard
  paste on GNOME.
- `inject/linux_x11.py` (`xdotool` + `xclip`/`xsel`) remains implemented for
  X11 sessions and XWayland testing, selected only when
  `XDG_SESSION_TYPE=x11` or forced via config.

### Hotkey: `hotkey/actions.py` (evdev on Wayland, pynput on X11)

- `pynput` relies on X11 and will not see keys pressed in native Wayland
  windows, so it is only the X11 backend.
- On this machine the injector/UI use the multi-action evdev listener in
  `hotkey/actions.py` to read `/dev/input/event*` directly for all four
  operations (push-to-talk `right_alt`, toggle `ctrl+alt+space`, start `f9`,
  stop `f10` by default). That requires the user to be in the `input` group
  (see below). The legacy single-key `linux_evdev.py`/`linux_pynput.py`
  listeners remain available.
- Shortcut bindings persist in `~/.config/ne-asr/settings.json` and can be
  edited from the GTK panel (`scripts/run_ui.sh`) or by hand; see
  `README.md` §Hotkey for syntax and validation rules.
- Alternative documented in `docs/WAYLAND_NOTES.md`: a GNOME custom shortcut
  bound to Right Alt that invokes the injector over the local socket, for
  setups where granting `input` group access is not possible.

### Terminal edge case

On GNOME Wayland, unprivileged processes cannot reliably query the focused
window class (no foreign-toplevel protocol for this, and GNOME Shell does not
expose it over D-Bus by default). Terminal detection (`gnome-terminal`,
`konsole`, `alacritty`, `kitty` → Ctrl+Shift+V) is therefore best-effort on
X11/XWayland; on native Wayland the limitation is documented in
`docs/WAYLAND_NOTES.md` and `README.md`. The workaround is the configurable
paste shortcut: start the injector with
`NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v` when dictating into a terminal.

## 4. Packages to install (exact commands)

Required for the chosen Wayland backend and audio capture:

```bash
sudo apt update
sudo apt install -y wl-clipboard ydotool python3-venv python3-pip libportaudio2
# GTK4 control panel (scripts/run_ui.sh). The venv python cannot import the
# system gi modules by default; ui.py appends /usr/lib/python3/dist-packages.
sudo apt install -y python3-gi gir1.2-gtk-4.0
```

Optional — X11 fallback and XWayland testing:

```bash
sudo apt install -y xdotool xclip xsel
```

Optional — wlroots-only alternative (not expected to work on GNOME):

```bash
sudo apt install -y wtype
```

### Permission setup (required once, then log out/in)

```bash
# Needed by ydotoold (/dev/uinput) and by the evdev PTT hotkey (/dev/input/event*)
sudo usermod -aG input "$USER"

# Reload udev rules shipped by the ydotool package (creates GROUP=input on /dev/uinput)
sudo udevadm control --reload-rules
sudo udevadm trigger /dev/uinput
```

Log out and back in (or reboot), then verify:

```bash
id -nG | tr ' ' '\n' | grep -x input   # should print: input
ls -l /dev/uinput                       # should be crw-rw---- root input
ls -l /dev/input/event* | head          # should be readable via input group
```

Enable and start the ydotool daemon (user service, default socket
`$XDG_RUNTIME_DIR/.ydotool_socket`):

```bash
systemctl --user daemon-reload
systemctl --user enable --now ydotool.service
systemctl --user status ydotool.service
```

Quick capability probes after installation (run before relying on them):

```bash
# Should type "a" into the focused field if ydotool is working
ydotool key 30:1 30:0

# Expected to fail on GNOME (no virtual-keyboard protocol); works on wlroots
wtype "probe" || echo "wtype unsupported on this compositor"

# Clipboard round-trip
printf 'probe' | wl-copy && wl-paste
```

### Python virtualenv (used from Phase 1 onward)

```bash
cd ne-asr
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -U pip
# After pyproject.toml exists:
# python -m pip install -e ".[dev]"
python -c "import sounddevice; print(sounddevice.query_devices())"
```

## 5. Phase 3/4 manual test results

> **Update:** the system packages listed in §4 are now installed
> (`wl-clipboard`, `ydotool`, `xdotool`, `xclip`, `xsel`, `libportaudio2`),
> `ydotool.service` is active with `/run/user/1000/.ydotool_socket`, and
> `prakash` is in the `input` group (verified with `id -nG` in a fresh shell;
> shells started before the `usermod` may still lack it — use log out/in or
> `newgrp input`); microphone capture works (default PipeWire source, 16 kHz
> capture verified).

### Injection probes (initial validation with locally extracted tools)

Before the system apt packages were installed, `wl-clipboard` and `ydotool`
`.deb` files were downloaded and extracted to
`/tmp/opencode/local-tools/usr/bin`, and `ydotoold` was started manually with
`--socket-path=/tmp/opencode/ytest.sock`. These probes exercised
`LinuxWaylandInjector.inject(...)` directly (not the evdev hotkey or the
microphone):

| Target | Result | Notes |
| --- | --- | --- |
| GNOME Text Editor | **PASS** | Injected `म आज office जान्छु — editor test`; saved file matched. |
| Firefox (snap) textarea | **PASS** | Local page with focused textarea received the exact `म आज office जान्छु — firefox probe` string via input event. |
| gnome-terminal | **PASS** (with Ctrl+Shift+V) | `NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v`; `नमस्ते terminal world` pasted intact. Default Ctrl+V does not paste; no window-class detection on GNOME Wayland. |
| GTK entry (`zenity --entry`) | **PASS** | Mixed-script paste matched; previous clipboard `CLIP-ORIGINAL` restored. |
| VS Code editor | **NOT VERIFIED** | Isolated-profile probe: `inject` returned true but the saved file still contained only `START` (focus not confirmed in the automated probe). Manual test needed. |
| Slack / Discord input | **NOT TESTED** | Apps not installed on this machine. |

### Real-microphone end-to-end pipeline test — PASS (loopback playback + virtual Right Alt)

Run through the actual `scripts/run_injector.sh --no-tray` (launched with
`sg input` because that shell predated the group change), with
`ydotool.service` active and the real default microphone:

- Injector auto-started `asr-daemon` (port 8765); evdev listener opened 2
  devices for `KEY_RIGHTALT` (physical `AT Translated Set 2 keyboard` and
  `ydotoold virtual device`).
- Right Alt press/release emitted via `ydotool key 100:1` / `100:0` (so the
  real evdev state machine ran). Fixture TTS was played through the speakers
  and captured by the real microphone; VAD kept 5.25 s of speech.
- Run 1 (zenity target; target focus unconfirmed): transcript
  `म आज अफिस जान्छु र मिटिङमा प्रोजेक्टको बारेमा कुरा गर्छु।`, release→idle
  **13.03 s** including model load.
- Run 2 (controlled GTK4 entry target with focus logging): transcript
  `म आज अफिर जान्छु र मिटिङमा प्रोजेक्टको बारेमा कुरा गर्छु।` (one word
  differed through speaker→mic acoustics), release→idle **12.03 s** including
  ~1.9 s model load; target entry received the pasted text and Enter activated
  it; clipboard restored to `CLIP-BEFORE`; daemon stopped; port 8765 free.
- Real-mic silence smoke test: 2 s recording returned empty text/no speech
  (`{"ok":true,"text":"","language":"ne","duration_ms":0}`), no model load.
- Primary model `DontHash/neptrans-v4-ct2`, 16 CPU threads, `performance`
  profile (machine is currently left on `performance`; `power-saver` takes
  ~35–58 s). The **5-second target is not met**; see `README.md` for full
  measurements.

### GUI control panel + multi-action shortcuts — PASS (real-event probes)

Verified after the GTK4 panel (`scripts/run_ui.sh`, `ne-asr-ui`) and the
four-operation shortcut system were added:

- **Real UI smoke (Xvfb, scratch port 18765, all-real collaborators):** the
  panel auto-started a real `asr-daemon`, the real evdev listener came up
  (`Global shortcuts active (evdev)`), the real microphone probe verified the
  default device (index 13, 5600 frames @ 16 kHz, RMS 0.0033 — quiet room
  ambience) and enabled Start; a real 1.5 s recording was transcribed by the
  primary model to `Thank you.` (`en`, 1.51 s speech, ~11 s release→
  transcript at the `performance` profile) and displayed as a panel preview
  **without injection** (Stop button is preview-only by design; global
  shortcuts still inject). Closing the panel stopped the worker, shut down
  only the auto-started daemon, and freed the port.
- **pynput (X11) probe:** under Xvfb, `xdotool` XTest keys (`Alt_R` hold +
  release, `Ctrl_L`+`Alt_L`+`space`, `F9`, `F10`) drove a real
  `PynputActionHotkeyListener` — all four down/up pairs correct.
- **evdev (Wayland) probe:** a virtual `uinput` keyboard emitting real kernel
  keycodes (`KEY_RIGHTALT`=100, `KEY_LEFTCTRL`+`KEY_LEFTALT`+`KEY_SPACE`,
  `KEY_F9`, `KEY_F10`) drove a real `EvdevActionHotkeyListener` — all four
  down/up pairs correct.
- **Automated UI tests:** 25 tests in `tests/test_ui.py` (run with
  `xvfb-run -a .venv/bin/pytest -q -m ui`; also pass natively on Wayland):
  window construction, settings load/fallback, microphone
  enable/privacy/failure flows, Start/Stop preview flow, shortcut capture
  dialog (chords, single right modifier, unsafe-key and conflict rejection,
  cancel/clear), live save with listener suspend/resume, save-failure and
  listener-failure fallback + retry, daemon-failure states. Full suite:
  **289 passed, 1 skipped, 1 deselected** (`-m "not smoke"`).

### Live physical push-to-talk test — pending

| Target | Backend | Result | Notes |
| --- | --- | --- | --- |
| Text Editor (GNOME Text Editor) | Wayland | pending live E2E | injection probe passed |
| Firefox textarea | Wayland | pending live E2E | injection probe passed |
| VS Code editor | Wayland / XWayland | pending | injection not confirmed, focus unresolved |
| Slack / Discord input | Wayland / XWayland | pending | apps not installed |
| gnome-terminal | Wayland | pending live E2E | needs `NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v` |

A live human voice with the physical Right Alt key has not been recorded yet;
the loopback run above already covered every code path except the physical key
press and acoustic room/mic speech (instead using a virtual key event and
speaker playback captured by the real mic).
