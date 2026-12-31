# Wayland Notes — injection, hotkeys, and terminal edge cases

This machine runs **GNOME on Wayland** (`XDG_SESSION_TYPE=wayland`,
`WAYLAND_DISPLAY=wayland-0`, `XDG_CURRENT_DESKTOP=ubuntu:GNOME`). Wayland
deliberately blocks the X11 tricks (`xdotool`, `pynput`/XRecord) from reaching
native Wayland clients, so the MVP uses the following stack on this session:

| Concern | Backend | Mechanism |
| --- | --- | --- |
| Clipboard | `wl-copy` / `wl-paste` (`wl-clipboard`) | Wayland clipboard protocol |
| Paste keystroke | `ydotool` + `ydotoold` | Linux `uinput` virtual keyboard |
| Push-to-talk hotkey | `hotkey/linux_evdev.py` | reads `/dev/input/event*` directly |
| Alternative keystroke tool | `wtype` (wlroots only) | virtual keyboard protocol |

Session selection lives in `inject/linux_detect.py` and `hotkey/__init__.py`:
`XDG_SESSION_TYPE=wayland` selects `LinuxWaylandInjector` and the evdev
listener; `XDG_SESSION_TYPE=x11` selects `LinuxX11Injector` and pynput.

## 1. Required packages and permissions (Wayland)

```bash
sudo apt update
sudo apt install -y wl-clipboard ydotool libportaudio2
# Optional, only if you also want the X11 fallback / XWayland testing:
sudo apt install -y xdotool xclip xsel
# Optional, wlroots compositors (Sway/Hyprland) only — see wtype below:
sudo apt install -y wtype

# evdev hotkey needs read access to /dev/input/event*; ydotoold needs /dev/uinput
sudo usermod -aG input "$USER"
```

Log out and back in (or reboot) so the new `input` group applies. Then verify:

```bash
id -nG | tr ' ' '\n' | grep -x input          # should print: input
ls -l /dev/uinput                             # group input (or your user ACL)
ls -l /dev/input/event* | head                # crw-rw---- root input
```

### ydotool daemon and `/dev/uinput`

`ydotool` is only a client. The `ydotoold` daemon opens `/dev/uinput` and
creates the virtual keyboard; the client talks to it over
`$XDG_RUNTIME_DIR/.ydotool_socket` (override with `YDOTOOL_SOCKET`). Ubuntu's
`ydotool` package ships a user service and the uinput udev rule:

- `/usr/lib/systemd/user/ydotool.service` (runs `/usr/bin/ydotoold`)
- `/usr/lib/udev/rules.d/80-uinput.rules`:
  `KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"`

Start and enable it:

```bash
sudo udevadm control --reload-rules
sudo udevadm trigger /dev/uinput
systemctl --user daemon-reload
systemctl --user enable --now ydotool.service
systemctl --user status ydotool.service --no-pager
ls -l "$XDG_RUNTIME_DIR/.ydotool_socket"
```

If the socket is missing, `ne-asr-injector` refuses to start and prints the
exact `systemctl` command. You can also test by hand once the socket exists:

```bash
ydotool key 30:1 30:0      # types "a" in the focused window
```

**ydotool 1.0.4 key syntax** (the version in Ubuntu 26.04): key arguments are
numeric Linux input codes, not names:

| Key | Code | Example |
| --- | --- | --- |
| Left Ctrl | 29 | press: `29:1`, release: `29:0` |
| Left Shift | 42 | `42:1` / `42:0` |
| V | 47 | `47:1` / `47:0` |
| Enter | 28 | `28:1 28:0` |
| A | 30 | `30:1 30:0` |

So Ctrl+V is `ydotool key 29:1 47:1 47:0 29:0`; Ctrl+Shift+V is
`ydotool key 29:1 42:1 47:1 47:0 42:0 29:0`.

### `wl-copy` implementation note

`wl-copy` forks a background process that keeps serving the clipboard. That
child inherits stdout/stderr, so capturing those as pipes makes Python wait
until the timeout even though the copy succeeded. `LinuxWaylandInjector`
therefore calls `run_command(..., capture=False)`, which sends stderr to a
temporary file instead of a pipe. (`wl-copy` returns in ~0.06 s this way.)

### `ydotool type` is not a Nepali fallback

On ydotool 1.0.4, `ydotool type` maps characters to keyboard keycodes and
silently drops characters it cannot map. Probe result for
`ydotool type -- "नमस्ते hello 123"` in GTK entry: the field received
`" hello 123"` — the Devanagari part was lost. Do **not** use `ydotool type`
for mixed Nepali transcripts. Clipboard paste is the supported path on GNOME.

## 2. Push-to-talk hotkey on Wayland

### Supported path: evdev (`hotkey/linux_evdev.py`)

The default hotkey is **Right Alt** (`KEY_RIGHTALT`, Linux input code 100).
On Wayland, `pynput` (X11 XRecord) cannot see keys pressed in native Wayland
windows, so the injector listens to `/dev/input/event*` directly with the
`evdev` Python package. Only keyboards that actually expose `KEY_RIGHTALT`
are opened, and key auto-repeat is deduplicated.

Permissions: membership in the `input` group (see above). If `/dev/input`
nodes are not group-readable on your system, add this udev rule:

```bash
# /etc/udev/rules.d/99-ne-asr-input.rules
KERNEL=="event*", SUBSYSTEM=="input", GROUP="input", MODE="0660"
```

```bash
sudo tee /etc/udev/rules.d/99-ne-asr-input.rules >/dev/null <<'EOF'
KERNEL=="event*", SUBSYSTEM=="input", GROUP="input", MODE="0660"
EOF
sudo udevadm control --reload-rules
sudo udevadm trigger /dev/input
```

Then log out and back in again. If the listener still cannot open any
keyboard, the injector exits with an error naming the denied device and both
fixes (`usermod -aG input` and the udev rule). This is the only fully
push-to-talk capable path on GNOME Wayland in this MVP.

### Alternative: compositor keybinding

A compositor (GNOME Settings → Keyboard → Custom Shortcuts) can bind a key or
combination to run a command. That requires a compositor keybinding instead of
evdev access, but be aware:

- GNOME custom shortcuts fire on key **press** only; they cannot tell when the
  key is released. True hold-to-talk therefore does not map directly onto a
  plain "run command" shortcut. A wrapper that toggles record on/off would be
  a separate helper (not part of this MVP).
- Right Alt is normally **AltGr** (used for special characters). Rebinding it
  in GNOME Settings can break AltGr input; prefer a different key for toggle
  style bindings.

The `NE_ASR_HOTKEY_BACKEND` environment variable can force `pynput` or `evdev`
for testing (`pynput` only sees X11/XWayland focus).

## 3. Terminal edge case

Terminals do not paste with Ctrl+V; they use **Ctrl+Shift+V** (Ctrl+V is
quoted-insert in bash).

- **X11:** `LinuxX11Injector` asks `xdotool getactivewindow
  getwindowclassname` and automatically sends `ctrl+shift+v` for known
  terminals (`gnome-terminal`, `gnome-terminal-server`, `konsole`, `alacritty`,
  `kitty`, `xterm`, …; see `TERMINAL_WINDOW_CLASSES` in `config.py`).
- **Wayland (GNOME):** unprivileged clients cannot reliably query the focused
  window class, so automatic terminal detection is **not possible**. Sending
  Ctrl+V in a terminal is interpreted as quoted-insert, not paste.

Workaround for a terminal session on Wayland:

```bash
NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v scripts/run_injector.sh
```

This setting is global for the injector (not per-window): while it is set,
every app receives Ctrl+Shift+V. Most apps paste with it, but some (e.g.
VS Code) bind Ctrl+Shift+V to a different command. Restart the injector
without the variable when you are not dictating into a terminal.

Verified in this session with GNOME Terminal and `ydotool`: with
`NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v`, injecting
`"नमस्ते terminal world"` pasted the full mixed-script string.

## 4. `wtype` on GNOME

`wtype` uses the `zwp_virtual_keyboard_manager_v1` protocol, which GNOME/Mutter
does not expose to regular clients. On GNOME it fails:

```bash
wtype "probe"   # fails on GNOME; works on wlroots (Sway, Hyprland, ...)
```

The Wayland injector can still use `wtype` when it is the only/selected
keystroke tool (`keystroke_tool="wtype"` in code) or as an automatic fallback
when `wtype` is installed and `ydotool` fails, which is useful on wlroots
compositors. It is not a working substitute for ydotool on this GNOME machine.

## 5. Clipboard behaviour and limitations

- The injector reads the previous clipboard as plain text (`wl-paste
  --no-newline`), writes the transcript with `wl-copy`, sends the paste
  shortcut, waits **1 second** so slower clients such as office suites can
  finish reading it, then restores the previous plain-text clipboard.
  Non-text clipboard contents (images, rich HTML) are not preserved.
- If `wl-copy` fails, the injector logs the fix and (only if `wtype` is
  installed) falls back to `wtype -- <text>`; on GNOME there is no working
  direct-typing fallback, so the error state is shown instead.
- Focused-window detection is only implemented for X11 via xdotool.

## 6. Quick probes after installing packages

```bash
# 1. Clipboard round-trip
printf 'probe' | wl-copy && wl-paste --no-newline; echo

# 2. ydotool virtual keyboard (types "a" into the focused field)
systemctl --user is-active ydotool.service
ydotool key 30:1 30:0

# 3. evdev hotkey permissions
.venv/bin/python - <<'PY'
import evdev
for path in evdev.list_devices():
    try:
        dev = evdev.InputDevice(path)
    except PermissionError:
        print(path, "PERMISSION DENIED")
        continue
    keys = dev.capabilities(absinfo=False).get(evdev.ecodes.EV_KEY, [])
    if evdev.ecodes.KEY_RIGHTALT in keys:
        print(path, dev.name, "supports KEY_RIGHTALT")
PY

# 4. Injector preflight (does not start the hotkey listener)
scripts/run_injector.sh --check
```
