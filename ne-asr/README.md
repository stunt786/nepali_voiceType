# ne-asr

Offline Nepali and English speech recognition for Linux desktops. Hold a global
shortcut, speak, and release it to insert the recognized text at the caret in
the focused application. Dictation is intended to work across desktop apps,
including browsers, editors, and office suites.

The app uses faster-whisper/CTranslate2 for recognition. The main GTK window is
for settings: microphone access, recognition model, and keyboard shortcuts.
While you dictate, a small floating HUD shows the microphone level and live
partial transcript. It warns when no microphone signal is detected for several
seconds. The final recognized text is pasted when the shortcut is released.

## Features

- Nepali, English, and mixed Nepali/English recognition.
- Global push-to-talk and start/stop shortcuts.
- Live partial text and a live audio meter in the listening HUD.
- Model selection and shortcut editing in the GTK settings window.
- Clipboard-based text insertion, which preserves Devanagari text on GNOME
  Wayland.
- Local model caching; after the model has been downloaded, recognition can
  run offline.

## Requirements

- Linux with X11 or Wayland. GNOME Wayland is the primary documented setup.
- Python 3.11 or newer.
- GTK 4 and PyGObject for the settings window.
- PortAudio (`libportaudio2`) and a working microphone.
- A usable systemwide shortcut listener and text injection backend. On GNOME
  Wayland, the app uses `evdev` for global keys and `ydotool` plus
  `wl-clipboard` for insertion. These need access to `/dev/input/event*` and
  `/dev/uinput` respectively.

See [Linux setup](docs/LINUX_SETUP.md) and [Wayland notes](docs/WAYLAND_NOTES.md)
for platform packages, permissions, and troubleshooting.

## Install

On Ubuntu or a similar Debian-based desktop:

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip python3-gi gir1.2-gtk-4.0 \
  libportaudio2 wl-clipboard ydotool

cd ne-asr
python3 -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/python -m pip install -e '.[evdev,x11,tray]'
```

For GNOME Wayland, set up `ydotoold` and the input-device permissions as
described in [Linux setup](docs/LINUX_SETUP.md). Log out and back in after
changing group membership.

## Run

Start the settings window:

```bash
scripts/run_ui.sh
```

The settings window starts the ASR daemon and global shortcut listener. Leave
the app running in the background to dictate in other applications. If you
prefer separate processes, use:

```bash
scripts/run_daemon.sh
scripts/run_injector.sh
```

You can check the injection and daemon setup without starting dictation:

```bash
scripts/run_injector.sh --check
```

## Shortcuts

Default global bindings:

| Action | Shortcut | Behavior |
| --- | --- | --- |
| Push to talk | Right Alt | Hold while speaking; release to transcribe and insert |
| Toggle listening | Ctrl+Alt+Space | Press once to start, again to stop and insert |
| Start listening | F9 | Start without holding a key |
| Stop listening | F10 | Stop and insert the transcript |

Change shortcuts in the **Settings** tab. On GNOME Wayland, the listener reads
keyboard events through evdev, which requires suitable permissions on
`/dev/input/event*`. Right Alt can also be used by some keyboard layouts as
AltGr; change the binding if you need it for typing.

## Listening and insertion behavior

The settings window does not contain a dictation editor or transcript field.
When a global shortcut starts recording, the floating HUD shows the mic icon,
input level, and live partial transcript. If the captured audio stays below the
input threshold for about four seconds, the HUD turns red and advises checking
the microphone or focus. Releasing the push-to-talk key stops capture and
inserts the final recognition result into the currently focused text field.

Keep the intended text field focused before using the shortcut. Desktop
compositors control application focus; on Wayland, ne-asr cannot reliably
inspect which application owns keyboard focus. Injection reports that the
paste command was sent, but it cannot confirm that every target application
accepted the text.

On GNOME Wayland, insertion uses the clipboard and a simulated Ctrl+V. The
dictated text remains on the clipboard for one second so slower clients, such
as office suites, can finish reading it, then the previous plain-text clipboard
contents are restored. Some office apps or custom shortcuts may still require
their paste behavior to be adjusted. See [Wayland notes](docs/WAYLAND_NOTES.md).

## Models

Choose **Automatic (recommended)** or one of the listed Nepali-capable models
in Settings. The preference is saved in `~/.config/ne-asr/settings.json` and
applies the next time the ASR service starts. The first use may download model
files; later runs use the local cache. The live HUD uses an already cached fast
model when available and otherwise uses the primary model.

The model path and repository list can also be set through environment
variables:

- `NE_ASR_MODEL_PATH`: local CTranslate2 model directory containing
  `model.bin` and `tokenizer.json`.
- `NE_ASR_MODEL_REPOS`: comma-separated Hugging Face repository IDs, tried in
  order.
- `NE_ASR_OFFLINE=1`: do not download missing models.

## Configuration and troubleshooting

Settings are stored at `~/.config/ne-asr/settings.json`. The ASR model cache
and daemon logs are under `~/.cache/ne-asr/` by default.

Useful checks:

```bash
scripts/run_injector.sh --check
systemctl --user status ydotool.service
ydotool key 30:1 30:0 # should type "a" in the focused text field
```

If audio records but text does not appear, check that the destination has an
active text caret, verify `ydotoold` is running, and review the Activity section
in Settings. On Wayland, the default paste shortcut is Ctrl+V. Terminals usually
need Ctrl+Shift+V; set `NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v` when launching
the app for terminal-focused dictation. GNOME Wayland does not expose reliable
focused-window class detection to ordinary apps.

## Development

Install development dependencies with:

```bash
.venv/bin/python -m pip install -e '.[dev,evdev,x11,tray]'
```

Run the unit suite with `pytest`. Model-backed smoke tests may require a cached
model and microphone-free UI tests may require a virtual display; see the test
markers in `pyproject.toml`.

The Windows port is planned but not implemented. See
[Windows port plan](docs/WINDOWS_PORT_PLAN.md).
