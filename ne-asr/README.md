# ne-asr — Offline Nepali/English Desktop Dictation

Push-to-talk desktop dictation for **Nepali/English code-switched speech**.
Hold **Right Alt**, speak, release: the mixed Devanagari/Latin transcript is
inserted into whatever window has keyboard focus. Everything except the
one-time model download runs locally — no cloud APIs, no telemetry.

Linux-first MVP (Ubuntu 26.04 / GNOME Wayland) with a two-process design that
keeps the ASR side portable to Windows (see
[`docs/WINDOWS_PORT_PLAN.md`](docs/WINDOWS_PORT_PLAN.md)).

> **Status:** System packages are now installed (`ydotool.service` active,
> microphone capture works). `289` automated tests pass (1 skipped, see
> [Tests](#tests)), real injection probes passed in GNOME Text Editor,
> Firefox, GNOME Terminal and a GTK entry, a **GTK4 control panel** with
> microphone access check, Start/Stop buttons and configurable shortcut keys
> for every operation is implemented and verified end-to-end (real daemon
> auto-start + real microphone probe + real recording transcribed into the UI
> preview), and the multi-action shortcut listeners were verified with real
> key events on both backends (pynput/X11 via `xdotool`, evdev via a virtual
> `uinput` keyboard). The
> **complete pipeline has been exercised end-to-end with the real microphone**:
> virtual Right Alt key event → evdev listener → `scripts/run_injector.sh` →
> auto-started daemon → real mic capture (fixture TTS played through the
> laptop speakers into the default mic) → primary ASR model → clipboard paste
> into a focused GTK4 entry, with clipboard restored and daemon shut down.
> Still pending: a live human voice + physical Right Alt hold repeated across
> Text Editor, Firefox, VS Code, Slack/Discord and terminal (VS Code and
> Slack/Discord remain unverified). The 5-second end-to-end latency target is
> **not met** with the primary large model on this CPU (see
> [Measured latency](#measured-latency)). See
> [Manual test matrix](#manual-test-matrix) and
> [`docs/LINUX_SETUP.md`](docs/LINUX_SETUP.md).

## Architecture

```text
Right Alt (hold) ──▶ injector process (Python on Linux) ──▶ focused app
                          │  line-delimited JSON over TCP 127.0.0.1:8765
                          ▼
                     asr-daemon process (Python)
                     microphone (sounddevice/PortAudio) → ring buffer →
                     energy VAD → faster-whisper (CTranslate2, CPU int8)
```

| Process | Entry point | Responsibilities |
| --- | --- | --- |
| `asr-daemon` | `python -m ne_asr.daemon` / `scripts/run_daemon.sh` | Loopback TCP server, lazy model load, microphone capture, energy VAD trimming, faster-whisper inference, single-recording enforcement, graceful shutdown |
| `injector` | `python -m ne_asr.injector` / `scripts/run_injector.sh` | Global shortcut keys (push-to-talk, toggle, start, stop), daemon auto-start, state machine (`idle` / `recording` / `transcribing` / `error`), transcript injection, optional tray indicator |
| `ui` | `python -m ne_asr.ui` / `scripts/run_ui.sh` / `ne-asr-ui` | GTK4 control panel: microphone access check, Start/Stop listening buttons, transcript preview/copy, shortcut capture + editing. Reuses the injector controller in-process; the daemon is auto-started the same way |

Protocol commands (`protocol.py`, one JSON object per line, UTF-8):

```json
{"cmd":"ping"}           -> {"ok":true}
{"cmd":"record_start"}   -> {"ok":true}
{"cmd":"record_stop"}    -> {"ok":true,"text":"...","language":"ne|en|mixed","duration_ms":1234}
{"cmd":"shutdown"}       -> {"ok":true,"shutting_down":true}
```

Errors are returned as `{"ok":false,"error":"<code>","message":"<details>"}`
(e.g. starting a second recording returns `already_recording`; no speech
returns `text: ""` with `language: "ne"` and no error). The socket binds to
`127.0.0.1` only.

## Repository layout

```text
ne-asr/
  README.md
  pyproject.toml
  .gitignore
  src/ne_asr/
    __init__.py
    config.py        # ports, paths, model resolver, hotkey/terminal config
    audio.py         # sounddevice capture + ring buffer + energy VAD
    asr.py           # faster-whisper wrapper, model load, transcribe(), CLI
    daemon.py        # asyncio TCP server, JSON protocol, lifecycle
    protocol.py      # message schemas + validation
    inject/          # backend selection + X11 / Wayland injectors
    hotkey/          # backend selection + pynput (X11) / evdev (Wayland)
    hotkey/actions.py  # multi-action chord listener (all shortcut operations)
    shortcuts.py     # shortcut key catalog, parser and conflict validation
    settings.py      # ~/.config/ne-asr/settings.json load/save
    injector.py      # Process B: hotkey -> daemon client -> injection
    ui.py            # GTK4 control panel (mic access, Start/Stop, shortcuts)
    tray.py          # optional pystray status indicator (import-guarded)
  tests/             # 290 fast tests (incl. GTK UI tests) + 1 real-model smoke test
  tests/fixtures/sample_nepali_mixed.wav
  scripts/
    run_daemon.sh
    run_injector.sh
    run_ui.sh
    manual_inject_test.sh
    dev_env_probe.sh
  docs/
    LINUX_SETUP.md
    WAYLAND_NOTES.md
    WINDOWS_PORT_PLAN.md
```

## Install

Tested with **Ubuntu 26.04**, GNOME Wayland, Python 3.14.4 (requires Python
≥ 3.11), i7-13620H CPU.

### 1. System packages and permissions

```bash
sudo apt update
sudo apt install -y wl-clipboard ydotool python3-venv python3-pip libportaudio2
# GTK4 control panel (scripts/run_ui.sh); venvs cannot see system gi otherwise,
# so ui.py appends /usr/lib/python3/dist-packages to sys.path automatically:
sudo apt install -y python3-gi gir1.2-gtk-4.0
# Optional X11 / XWayland fallback:
sudo apt install -y xdotool xclip xsel
# Optional wlroots-only alternative (NOT expected to work on GNOME):
sudo apt install -y wtype

# evdev push-to-talk needs read access to /dev/input/event*; ydotoold needs /dev/uinput
sudo usermod -aG input "$USER"
```

Log out and back in so the `input` group applies, then:

```bash
id -nG | tr ' ' '\n' | grep -x input          # should print: input
ls -l /dev/uinput /dev/input/event* | head    # readable via input group
systemctl --user daemon-reload
systemctl --user enable --now ydotool.service
systemctl --user status ydotool.service --no-pager
```

If `/dev/input/event*` is still not readable through the `input` group, install
the udev rule from [`docs/WAYLAND_NOTES.md`](docs/WAYLAND_NOTES.md):

```bash
echo 'KERNEL=="event*", SUBSYSTEM=="input", GROUP="input", MODE="0660"' \
  | sudo tee /etc/udev/rules.d/99-ne-asr-input.rules
sudo udevadm control --reload-rules && sudo udevadm trigger /dev/input
```

Microphone capture uses PipeWire/PulseAudio via PortAudio (`libportaudio2`).
Check it inside the venv:

```bash
.venv/bin/python -c "import sounddevice as sd; print(sd.query_devices())"
```

### 2. Python environment

```bash
cd ne-asr
python3 -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/python -m pip install -e ".[dev,x11,evdev,tray]"
```

Extras: `x11` = pynput, `evdev` = evdev, `tray` = pystray + Pillow, `dev` =
pytest. `sounddevice`, `numpy`, `faster-whisper`, `huggingface-hub` are core
dependencies. If `pystray`/`Pillow` are missing, the injector still works and
prints states to stdout.

### 3. First run (model download)

The daemon resolves the ASR model lazily on the first `record_stop`:

1. `NE_ASR_MODEL_PATH` — local CTranslate2 model directory (must contain
   `model.bin` and `tokenizer.json`);
2. otherwise the configured Hugging Face repos, in order:
   `DontHash/neptrans-v4-ct2` (primary, NepTrans v4 large-v3 CT2, ~1.55 GB),
   `sparshrestha/finetuned-whisper-small-nepali-ct2`,
   `ayushkhadkaa/whisper-medium-nepali-ct2-int8`;
3. otherwise fails loudly with per-repo errors and fixes.

Each failure is logged and surfaced; a fallback is only used after the earlier
repo failed (never silently). Models are cached under `~/.cache/ne-asr/models/`
(override with `NE_ASR_CACHE_DIR`). The downloader checks the cache first, so
after the first successful download the daemon works offline; set
`NE_ASR_OFFLINE=1` (or `HF_HUB_OFFLINE=1`) to forbid network access entirely.
No other runtime network calls are made.

To pre-download and test the model once (network used only if not cached):

```bash
.venv/bin/python -m ne_asr.asr --file tests/fixtures/sample_nepali_mixed.wav
```

Current fixture output (primary model):

```text
Transcript: म आज अफिस जान्छु र मिटिङमा प्रोजेक्टको बारेमा कुरा गर्छु।
Language: ne (label=ne, probability=0.9953)
```

## Run

### Option A — GTK4 control panel (recommended for interactive use)

```bash
scripts/run_ui.sh                      # or: .venv/bin/ne-asr-ui
```

The panel is a thin front-end over the same `InjectorController` the CLI
injector uses:

1. **Enable Microphone Access** — reads the GNOME privacy switch
   (`org.gnome.desktop.privacy disable-microphone`, read-only; the UI never
   changes it), then captures a short probe (`audio.probe_microphone`) from
   the default input device and reports the device and level. If the privacy
   switch is off, the probe is not attempted and **Open Privacy Settings**
   launches `gnome-control-center privacy` (fallback: `xdg-open
   settings://privacy`). Start stays disabled until the probe succeeds.
2. **Start Listening / Stop Listening** buttons — Start begins a manual
   recording; Stop ends it and shows the transcript in the panel
   (**preview only: nothing is pasted into other windows** — use the global
   shortcuts or push-to-talk in the CLI injector when you want text inserted
   at the cursor). Copy/Clear buttons manage the preview.
3. **Shortcut keys** — one row per operation with its current binding
   (click a row’s button and press the new combination; Esc cancels, Clear
   unassigns, Reset restores defaults). Changes are validated, saved to
   `~/.config/ne-asr/settings.json`, and applied to the live global listener
   immediately (the listener is suspended while capturing so the keys being
   recorded are not also triggered). If new shortcuts fail to start, the
   previous listener is restored and the panel shows the error with a Retry
   button. Shortcut editing is disabled while recording/transcribing.

The panel auto-starts `asr-daemon` exactly like the injector (or reuses a
running one) and shuts down only a daemon it started itself. It needs the
system GTK4 Python bindings (`sudo apt install -y python3-gi gir1.2-gtk-4.0`);
see [Install](#1-system-packages-and-permissions). `--port N` and `--verbose`
are supported.

### Option B — injector auto-starts the daemon (headless / tray)

```bash
scripts/run_injector.sh
```

The injector checks the injection backend and hotkey first. If no daemon is
listening on `127.0.0.1:8765`, it starts `python -m ne_asr.daemon` with output
appended to `~/.cache/ne-asr/daemon.log`, and shuts it down again when the
injector exits. A daemon that was already running is left alone.

- Hold **Right Alt**, speak, release — or use the other configured
  operations: **Ctrl+Alt+Space** toggles listening, **F9** starts, **F10**
  stops (all editable in the GUI panel or `settings.json`; see
  [Hotkey](#hotkey)).
- States are printed to stdout: `[state] idle: ...`, `[state] recording: ...`,
  `[state] transcribing: ...`, `[state] error: ...`; the transcript is printed
  as `Transcript [language]: ...`.
- `scripts/run_injector.sh --check` validates session, injector availability
  (including the `ydotoold` socket on Wayland) and daemon reachability without
  starting anything.
- `--no-tray` disables the optional tray indicator; `--verbose` enables debug
  logs; `--port N` overrides `NE_ASR_PORT`.

Preflight output on this machine once the system packages are installed should
look like:

```text
hotkey: right_alt
session: wayland (desktop=ubuntu:GNOME)
injector (linux_wayland): OK
asr-daemon 127.0.0.1:8765: not running yet (the injector will start it automatically)
```

### Option C — run the daemon separately

```bash
scripts/run_daemon.sh                 # terminal 1 (or: --port 8765 --verbose)
printf '{"cmd":"ping"}\n' | nc -N 127.0.0.1 8765
scripts/run_injector.sh               # terminal 2
```

Debug the protocol directly with `nc`:

```bash
printf '{"cmd":"ping"}\n' | nc -N 127.0.0.1 8765
printf '{"cmd":"shutdown"}\n' | nc -N 127.0.0.1 8765
```

`scripts/run_daemon.sh` and `scripts/run_injector.sh` use `.venv/bin/python`
(override with `NE_ASR_PYTHON`).

### Manual injection check (Phase 3)

```bash
scripts/manual_inject_test.sh
# Focus a text field in 5 seconds...
```

After 5 seconds it injects `नमस्ते hello world` through the selected backend
and prints PASS/FAIL hints (terminal paste combo, X11 force-type, docs links).
A custom string can be passed as the first argument.

## Configuration

All user-facing app text is English; transcripts preserve the recognized
Devanagari/Latin text unchanged.

### Hotkey

Four operations each have a configurable global shortcut (defaults):

| Action | Default | Behaviour |
| --- | --- | --- |
| Push-to-talk | `right_alt` | Hold to record, release to stop + insert transcript |
| Toggle listening | `ctrl+alt+space` | Press to start; press again to stop + insert |
| Start listening | `f9` | Press to start a manual recording (stays recording until stopped) |
| Stop listening | `f10` | Press to stop a manual/toggle recording + insert transcript |

- **Editing:** use the GUI panel (Option A) or edit
  `~/.config/ne-asr/settings.json` (`$XDG_CONFIG_HOME/ne-asr/settings.json`
  when set) directly:

  ```json
  {"version": 1, "shortcuts": {"push_to_talk": "right_alt",
   "toggle_listening": "ctrl+alt+space", "start_listening": "f9",
   "stop_listening": "f10"}}
  ```

  An empty string unassigns an action. Changes made in the panel apply to the
  running listener immediately; file edits apply on next start.
- **Accepted syntax:** modifiers `ctrl`, `right_ctrl`, `alt`, `right_alt`,
  `shift`, `right_shift`, `super`, `right_super` joined with `+` to one main
  key — a letter, digit, F1–F12, navigation key (`insert`, `delete`, `home`,
  `end`, `pageup`, `pagedown`, arrows), common punctuation, or a named key
  (`space`, `enter`, `tab`, …). Aliases such as `alt_r`, `alt_gr`, `Control_L`
  are also accepted.
- **Validation (loud, actionable errors):** unknown keys/actions, duplicate
  bindings, chords that are strict subsets of another binding (the subset
  would fire first), multiple main keys, and bare modifier-only chords other
  than a single right-side modifier are rejected. A single key alone must be
  a right-side modifier (`right_alt`, `right_ctrl`, `right_shift`,
  `right_super`), an F-key, or a navigation key — printable/editing keys
  (letters, digits, Space, Enter, Tab, …) and left-hand modifiers (`ctrl`,
  `alt`, `shift`, `super`) cannot be used alone because they would trigger
  while typing or on unrelated desktop chords.
- `NE_ASR_HOTKEY` overrides only the **push-to-talk** binding for that run
  (the settings file is not rewritten); an invalid value falls back to the
  saved binding with a visible warning in the panel.
- **Wayland:** `hotkey/actions.py` (evdev) reads `/dev/input/event*` directly
  (needs `input` group membership; exact udev rule in
  [`docs/WAYLAND_NOTES.md`](docs/WAYLAND_NOTES.md)). `pynput`/XRecord cannot see
  native Wayland key presses. A compositor keybinding is not a true
  push-to-talk substitute because GNOME custom shortcuts only fire on press.
- **X11:** the pynput backend in `hotkey/actions.py` via pynput.
- The legacy single-key listeners (`hotkey/linux_evdev.py`,
  `hotkey/linux_pynput.py`, `NE_ASR_HOTKEY`-style `create_hotkey_listener`)
  remain available for the old path.
- `NE_ASR_HOTKEY_BACKEND=pynput|evdev` forces a backend (defaults: `evdev` on
  Wayland, `pynput` on X11).
- Key auto-repeat is deduplicated; presses while `recording` or `transcribing`
  are ignored (except releasing push-to-talk / the stop operations).
- A push-to-talk release only stops a recording that push-to-talk started;
  it never stops a manual Start/toggle recording.

### Injection backends

Session detection (`inject/linux_detect.py`):

- `XDG_SESSION_TYPE=wayland` → `LinuxWaylandInjector`:
  - Clipboard: `wl-paste --no-newline` (save plain text), `wl-copy`
    (capture=False; `wl-copy` forks a clipboard owner so pipe capture hangs).
  - Paste: `ydotool key 29:1 47:1 47:0 29:0` (Ctrl+V) through `ydotoold`
    (`$XDG_RUNTIME_DIR/.ydotool_socket`, override `YDOTOOL_SOCKET`).
  - Restore previous plain-text clipboard after 250 ms.
  - `NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v` sends Ctrl+Shift+V instead
    (workaround for terminals on Wayland; global for all apps while set).
  - `wtype` is tried only if `wl-copy`/paste fails and `wtype` is installed;
    it does **not** work on GNOME (no virtual-keyboard protocol) and is useful
    only on wlroots compositors. `ydotool type` drops Devanagari characters
    (verified probe) and is not used.
- `XDG_SESSION_TYPE=x11` → `LinuxX11Injector`:
  - Clipboard: `xclip` (falls back to `xsel` if xclip is absent).
  - Paste: `xdotool key --clearmodifiers ctrl+v`, restore clipboard after
    250 ms.
  - Terminal window classes (`gnome-terminal`, `gnome-terminal-server`,
    `konsole`, `alacritty`, `kitty`, `xterm`, …) are detected with
    `xdotool getactivewindow getwindowclassname` and receive
    `ctrl+shift+v`.
  - Fallback/direct typing: `xdotool type --clearmodifiers --delay 12 -- text`
    when paste is blocked, or always with `NE_ASR_X11_FORCE_TYPE=1`.

### Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `NE_ASR_PORT` | `8765` | Loopback daemon port (`--port` overrides for both CLIs). |
| `NE_ASR_MODEL_PATH` | unset | Local CTranslate2 model directory; highest-priority model source. |
| `NE_ASR_MODEL_REPOS` | built-in list | Comma-separated ordered Hugging Face repo IDs overriding the default fallback list. |
| `NE_ASR_CACHE_DIR` | `~/.cache/ne-asr` | Cache root (models, `daemon.log`). On Windows `%LOCALAPPDATA%\ne-asr`. |
| `NE_ASR_OFFLINE` | unset | Truthy (`1/true/yes/on`) forbids model network downloads; cache only. `HF_HUB_OFFLINE=1` also honored. |
| `NE_ASR_HOTKEY` | `right_alt` | Overrides the push-to-talk shortcut for the run only (settings file untouched); invalid values fall back to the saved binding with a warning. |
| `NE_ASR_HOTKEY_BACKEND` | by session | Force `pynput` or `evdev`. |
| `NE_ASR_CPU_THREADS` | `min(16, cpu_count)` | CTranslate2 intra-op threads. |
| `NE_ASR_WAYLAND_PASTE_COMBO` | `ctrl+v` | Override Wayland paste combo (set `ctrl+shift+v` for terminals). Accepted values are validated; invalid values log a warning and fall back. |
| `NE_ASR_X11_FORCE_TYPE` | unset | Truthy skips clipboard and types via `xdotool type`. |
| `NE_ASR_PYTHON` | `.venv/bin/python` | Interpreter used by the shell scripts. |

## Measured latency

Measured on the development machine (Ubuntu 26.04, i7-13620H 10 cores /
16 threads, 14 GB RAM, CPU int8) with the bundled **5.53 s** clip, including
`language=None` auto-detection as required:

| Model | Power profile | Threads | Inference | Notes |
| --- | --- | --- | --- | --- |
| `DontHash/neptrans-v4-ct2` (primary, large-v3) | power-saver | 8 | 53.5 s (58 s wall) | model load ~3.3–3.8 s |
| primary | power-saver | 16 | 35.5 s | default threads |
| primary | performance | 12 | 12.4 s | |
| primary | performance | 8 | 13.25 s | |
| primary | performance | 16 | 10.9–12.1 s | load ~1.5 s; warm daemon release→idle **10.66 s** in E2E probe |
| `sparshrestha/finetuned-whisper-small-nepali-ct2` (fallback) | performance | 8/12/16 | 2.28–2.5 s | much worse transcript (see below) |

- **Phase 4 target of ≤ 5 s from key release to inserted text is NOT met**
  with the primary model on this CPU: warm release→idle was 10.66 s
  (release→transcript→injection into a GTK entry; first run with model load
  12.13 s), plus 0.3 s simulated capture in the probe.
- The small fallback reaches ~2.3–2.5 s inference but produced
  `मुहाँँज अफिस जान्छु र मितिङमा प्रोजेक्टको बारीमा कुराङ गर्छु` for the fixture
  (noticeably degraded), so it is only an automatic fallback, not the default.
- CPU power profile matters ~3–4×: switching from `power-saver` to
  `performance` (`powerprofilesctl set performance`) was required for the
  faster numbers. The small model was also ~2.3–2.5 s at all tested thread
  counts; 16 threads is the default for the primary model. The machine is
  currently left on `performance` for testing; `powerprofilesctl set power-saver`
  restores the slower default profile (~35–58 s on this CPU).

Idle `asr-daemon` memory before any recording (model not loaded): **41.7 MB
RSS**; model files load lazily on first `record_stop`.

## Test fixture provenance

`tests/fixtures/sample_nepali_mixed.wav` is **synthetic TTS**, not a human
recording: gTTS Nepali reading
“म आज office जान्छु र meeting मा project को बारेमा कुरा गर्छु।”, converted to
16 kHz mono signed-16-bit PCM, 5.53 s. Because the TTS pronounces English
loanwords in Devanagari phonetics, its transcript is Nepali script only
(`Language: ne`); it validates the pipeline and non-empty Devanagari output
but not true mixed-script output.

**Add real audio:** record yourself saying a mixed sentence (3–10 s), convert
to 16 kHz mono 16-bit WAV, and replace
`tests/fixtures/sample_nepali_mixed.wav` (keeping the filename; adjust the
smoke test only if you want to assert specific words). Verify with:

```bash
.venv/bin/python -m ne_asr.asr --file tests/fixtures/sample_nepali_mixed.wav
.venv/bin/pytest tests/test_asr_smoke.py -s
```

## Manual test matrix (Phase 3/4)

### Injection probes actually run (with extracted tools, not system-installed)

Because `sudo` was unavailable, `wl-clipboard` and `ydotool` binaries were
extracted from Ubuntu packages into `/tmp/opencode/local-tools/usr/bin`, and
`ydotoold --socket-path=/tmp/opencode/ytest.sock` was started manually for
these probes. The production `ydotoold` service and system packages still need
the install steps above. Each probe called `LinuxWaylandInjector.inject(...)`
against a real Wayland client:

| Target | Result (probe) | Notes |
| --- | --- | --- |
| GNOME Text Editor | **PASS** | Injected `म आज office जान्छु — editor test`; saved file matched. |
| Firefox (snap) textarea | **PASS** | Local `http://127.0.0.1` page with focused textarea; page received the exact mixed-script string. |
| GNOME Terminal | **PASS** with `NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v` | `नमस्ते terminal world` pasted intact. Default Ctrl+V does not paste in terminal; Wayland cannot detect the focused window class. |
| GTK entry (`zenity --entry`) | **PASS** | Paste verified and previous clipboard (`CLIP-ORIGINAL`) restored; used for the 10.66 s warm end-to-end latency probe with a synthetic recorder fed from the fixture. |
| VS Code editor | **NOT VERIFIED** | Isolated-profile probe injected (`inject` returned true) but the saved file still contained only `START`; focus was not confirmed in the probe. Needs a manual check. |
| Slack / Discord input | **NOT TESTED** | Apps not installed on this machine; manual check pending. |

### Real-microphone pipeline test — PASS (speaker loopback + virtual Right Alt)

After the system packages were installed (`ydotool.service` active, default
PipeWire microphone working), the full pipeline was run through the real
`scripts/run_injector.sh` script (under `sg input` because that shell predated
the `input` group addition; `prakash` is now in the `input` group):

1. Real `asr-daemon` was auto-started by the injector.
2. The evdev listener opened 2 devices (physical `AT Translated Set 2
   keyboard` + `ydotoold virtual device`) for `KEY_RIGHTALT`.
3. Right Alt press/release was emitted on the virtual keyboard
   (`ydotool key 100:1` / `100:0`), so the real evdev hotkey path ran.
4. The fixture sentence was played through the speakers and captured by the
   **real default microphone** (5.25 s of speech after VAD trimming).
5. The primary model transcribed it and the injector pasted it into a focused
   GTK4 entry; Enter activated the entry with the same text.

Results:
- Run 1 (zenity window; transcript verified, target focus not confirmed):
  `म आज अफिस जान्छु र मिटिङमा प्रोजेक्टको बारेमा कुरा गर्छु।`, release→idle 13.03 s.
- Run 2 (controlled GTK4 entry, focus confirmed): transcript
  `म आज अफिर जान्छु र मिटिङमा प्रोजेक्टको बारेमा कुरा गर्छु।` (one word differed:
  `अफिर` vs `अफिस` through speaker→mic acoustics), **12.03 s** release→idle
  including ~1.9 s model load, `57` characters inserted, clipboard restored
  to its previous value, daemon stopped and port 8765 released.
- Real-mic silence test: 2 s recorded → `{"ok":true,"text":"","language":"ne","duration_ms":0}`
  (no speech detected, no model load).

### GUI + multi-action shortcut verification — PASS (automated real-event probes)

Run after the GTK4 panel was added (Ubuntu 26.04 / GNOME Wayland host, Xvfb for
the windowed parts):

- **Real UI smoke (in-process, Xvfb, scratch port 18765):** window constructed
  with all-real collaborators — real `ensure_daemon` auto-started a real
  `asr-daemon`, the real evdev shortcut listener started, the real
  `probe_microphone` verified the default input device (index 13, level
  0.0033 over 5600 frames at 16 kHz) and enabled Start; a real 1.5 s ambient
  recording was transcribed by the primary model to `Thank you.` (`en`, 1.51 s
  speech) and shown as a UI preview **without** injection (by design for the
  Stop button; ~11 s release→transcript, consistent with the latency table);
  closing the window stopped the worker, shut down only the auto-started
  daemon, and freed the port.
- **pynput (X11) real probe:** under Xvfb, a real
  `PynputActionHotkeyListener` received synthetic XTest keys from `xdotool`
  (`Alt_R` hold/release, `ctrl+alt+space`, `F9`, `F10`) — all four
  down/up action pairs fired correctly.
- **evdev (Wayland) real probe:** a virtual `uinput` keyboard emitting real
  kernel keycodes (`KEY_RIGHTALT`, `KEY_LEFTCTRL`+`KEY_LEFTALT`+`KEY_SPACE`,
  `KEY_F9`, `KEY_F10`) drove a real `EvdevActionHotkeyListener` — all four
  down/up pairs fired correctly.
- Automated coverage: `tests/test_ui.py` (25 GTK tests: mic flow, Start/Stop
  enablement, capture dialog, save/conflict/reset/retry, daemon failure),
  `tests/test_shortcuts.py`, `tests/test_settings.py`,
  `tests/test_hotkey_actions.py`, plus controller action/manual/preview/
  listener-fallback tests in `tests/test_injector.py` and mic-probe tests in
  `tests/test_audio.py`.

### Live push-to-talk manual matrix — still pending

- Hold **Right Alt**, say “म आज office जान्छु”, release in Text Editor,
  Firefox textarea, VS Code, Slack/Discord, and gnome-terminal (with
  `NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v`). Record results in
  [`docs/LINUX_SETUP.md`](docs/LINUX_SETUP.md) §5. (If your terminal session
  predates `usermod -aG input`, log out/in or run `newgrp input` first.)

Results and observed latency are recorded in
[`docs/LINUX_SETUP.md`](docs/LINUX_SETUP.md).

## Known limitations

- **Latency:** primary large model takes ~11–12 s warm per 5.5 s utterance on
  this CPU at the performance power profile (~35–58 s at power-saver); the 5 s
  goal is not met without a faster CPU/GPU or a smaller model (with accuracy
  loss). Details above.
- **Wayland terminal detection:** GNOME Wayland does not expose focused window
  class to unprivileged clients. Terminals need the global
  `NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v` workaround; while set, every app
  receives Ctrl+Shift+V (VS Code binds it differently).
- **Wayland hotkey:** evdev requires `input` group membership (or the udev
  rule). A compositor keybinding is not true hold-to-talk. `pynput` only works
  on X11/XWayland.
- **`wtype` on GNOME:** GNOME/Mutter lacks `zwp_virtual_keyboard_manager_v1`;
  `wtype` fails there. It is only an alternative on wlroots compositors.
- **`ydotool type`:** drops unmapped characters (Devanagari lost in probe), so
  clipboard paste is the only working Wayland injection path on GNOME.
- **Clipboard:** only plain text is saved/restored; non-text clipboard contents
  (images, rich HTML) are lost on injection. `wl-copy` sets the clipboard via
  a background owner; the injector accounts for that.
- **X11 clipboard tools:** `xclip` preferred, `xsel` fallback; X11 window
  class detection is best-effort and may fail on some window managers.
- **Tray indicator:** optional; on GNOME it needs an AppIndicator/KStatusNotifier
  extension to be visible. Without tray deps or a tray host, stdout state
  lines remain available. Tray titles are ASCII-sanitized because X11 tray
  backends encode titles as latin-1.
- **Single recording:** a second `record_start` while recording returns
  `already_recording`; hotkey presses during recording/transcribing are
  ignored.
- **UI Stop is preview-only:** by design, the panel’s Stop Listening button
  shows the transcript in the panel instead of pasting it into the focused
  window (pasting into the panel itself would be useless). Use the global
  shortcuts (push-to-talk release, toggle, or stop key) or the CLI injector
  to insert at the cursor. The panel’s Copy button puts the preview on the
  clipboard manually.
- **Tray + GTK4 UI in one process:** pystray’s backend needs Gtk 3.0 while the
  panel uses Gtk 4.0, so they cannot share a process (`Namespace Gtk is
  already loaded with version 4.0`). They are separate entry points
  (`run_injector.sh` vs `run_ui.sh`), so this does not affect normal use; in
  the full test suite the tray test skips in that specific situation.
- **Microphone/VAD:** energy VAD (`min_speech_rms=0.004`, 200 ms padding,
  90 ms minimum speech) trims silence; very quiet speech or noisy environments
  may need tuning in `audio.py`. No speech returns empty text without error.
- **Right Alt is AltGr** on many keyboard layouts; holding it for dictation can
  affect layouts that use AltGr for characters.
- **Elevated windows (Windows plan):** UIPI blocks input from non-elevated
  processes into Administrator windows; documented in the Windows plan.
- **Accuracy:** the bundled fixture is synthetic TTS; real-world Nepali/English
  code-switch accuracy has not been benchmarked on human speech yet.
- **Windows:** plan only; no Windows code exists in this MVP.

## Tests

```bash
.venv/bin/pytest -m "not smoke"      # fast suite: 289 passed, 1 skipped, 1 deselected (model smoke)
xvfb-run -a .venv/bin/pytest -q -m ui   # GTK UI tests only, headless (25 tests in tests/test_ui.py)
.venv/bin/pytest tests/test_asr_smoke.py -s   # 4 tests incl. real model + fixture (~60 s)
.venv/bin/pytest                     # everything
```

Notes:

- The 1 skipped test is `test_tray_optional_helpers` when the whole suite
  runs in one process: collecting `test_ui.py` loads Gtk 4.0, after which
  pystray (Gtk 3.0) cannot import (`Namespace Gtk is already loaded with
  version 4.0`). Run standalone (`.venv/bin/pytest tests/test_injector.py`)
  it passes. See [Known limitations](#known-limitations).
- UI tests skip automatically when no display is available; use
  `xvfb-run -a` on headless machines (they also pass on a native Wayland
  session).
- PyGObject internal deprecation warnings from `gi.events`/`gi.overrides`
  are filtered in `pyproject.toml` (they are system-library noise, not
  project code).

- `test_protocol.py` — valid/invalid protocol messages and responses.
- `test_model_resolver.py` — env-first resolution, ordered fallback,
  offline/cache behavior, loud failures, fake downloader.
- `test_audio.py` / `test_config.py` — ring buffer, VAD trimming/silence,
  config/env validation, cache roots.
- `test_daemon.py` — headless asyncio daemon: bind, ping, errors, single
  recording, VAD/transcription failures, shutdown/release, SIGINT/SIGTERM-style.
- `test_injection_unit.py` — exact argv passed to xdotool/xclip/xsel/wl-copy/
  wl-paste/ydotool/wtype, clipboard restore, timeouts, `wl-copy` fork-safe
  capture.
- `test_hotkey.py` — evdev listener (fake devices), permissions errors and
  udev guidance, pynput fallback, session selection.
- `test_injector.py` — controller state machine, daemon client timeouts/
  cancellation, real daemon subprocess autostart/reuse/shutdown, tray guards,
  `ensure_daemon` failure diagnostics, plus multi-action dispatch, manual
  Start/Stop, push-to-talk source tracking, UI preview (`inject=False`),
  listener suspend/restart with last-known-good fallback and retry.
- `test_shortcuts.py` / `test_settings.py` — shortcut parser/validator
  (aliases, safe single keys, conflicts), settings load/save, `NE_ASR_HOTKEY`
  override.
- `test_hotkey_actions.py` — chord tracker, evdev/pynput action listeners
  with fake backends, backend selection.
- `test_ui.py` — GTK4 panel (Xvfb/native display): initial state, settings
  loading/fallback, microphone enable/privacy/open-settings flows, Start/Stop
  enablement, transcript preview/copy/clear, shortcut capture dialog
  (accept/reject/cancel/clear), live save + listener suspend/resume,
  save-failure and listener-failure fallback/retry, daemon failure states.
  `test_audio.py` also covers `probe_microphone` and
  `microphone_disabled_by_os`.
- `test_asr_smoke.py` — real faster-whisper model, fixture transcript and
  language label, silence handling.

## Docs

- [`docs/LINUX_SETUP.md`](docs/LINUX_SETUP.md) — Phase 0 probe output, chosen
  backend, exact apt commands, manual results and observed latency.
- [`docs/WAYLAND_NOTES.md`](docs/WAYLAND_NOTES.md) — `ydotoold`/`/dev/uinput`,
  evdev permissions + udev rule, compositor keybindings, terminal workaround,
  `wtype`/`ydotool type` probes.
- [`docs/WINDOWS_PORT_PLAN.md`](docs/WINDOWS_PORT_PLAN.md) — OS-agnostic
  modules, C# `SendInput`/`WH_KEYBOARD_LL` injector replacement, exact files to
  swap, PyInstaller/dotnet packaging and `windows-latest` workflow.
