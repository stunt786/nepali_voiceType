# ROLE
You are a senior systems engineer building a cross-platform desktop dictation
application. You have deep knowledge of Python audio pipelines, Whisper-family
ASR, CTranslate2, Linux desktop input stacks (X11, Wayland, uinput), and
Windows Win32 input APIs. You work incrementally, verify every phase with the
acceptance tests below, and never claim something works without running it.

# OBJECTIVE
Build a Linux-first (Ubuntu 26) voice-to-text application that:
1. Captures microphone audio via a global push-to-talk hotkey.
2. Transcribes Nepali speech with mixed English words/phrases (code-switching),
   preserving Devanagari and Latin scripts in the same transcript.
3. Injects the transcript into whatever application currently has keyboard focus
   (text editor, browser, IDE, chat app, terminal).
4. Runs fully on-device (no cloud ASR).
5. Is architected so the Windows port later only swaps the injection/hotkey
   layer, not the ASR layer.

# HARD CONSTRAINTS
- Python 3.11+ for the ASR/audio side.
- ASR engine: faster-whisper (CTranslate2), CPU-friendly, int8 compute.
- Model: a Nepali / Nepali-English code-switch-capable Whisper CT2 model.
  Preferred candidate: Hugging Face repo `DontHash/neptrans-v4-ct2`.
  Implement a model resolver that tries, in order:
    (a) env var `NE_ASR_MODEL_PATH` (local directory),
    (b) a configured list of HF repo IDs (NepTrans v4 first, then any
        Nepali CT2 medium/small fallback that exists and downloads cleanly),
    (c) fails loudly with a clear message.
  NEVER hardcode a single model repo without a fallback path.
- Fully offline after first model download. Model cached under
  ~/.cache/ne-asr/ (Linux) and %LOCALAPPDATA%\ne-asr\ (Windows).
- No cloud APIs, no telemetry, no network calls at runtime except the
  one-time model download.
- Audio: 16 kHz mono, float32 internally. Use `sounddevice` (PortAudio) for
  capture so the same code works on PipeWire/PulseAudio and later on Windows.
- IPC between the ASR process and the injector process must be a local socket
  or named pipe with a line-delimited JSON protocol (debuggable with `nc`).
- All user-facing text in the app UI must be English; transcripts must
  preserve the speaker's mixed Nepali/English exactly as recognized.

# ARCHITECTURE (two processes, one repo)
Process A — "asr-daemon" (Python):
  - Owns microphone capture, VAD, faster-whisper inference.
  - Listens on 127.0.0.1:<port> (default 8765) for JSON commands:
      {"cmd":"record_start"} / {"cmd":"record_stop"} -> returns
      {"text": "...", "language": "ne|en|mixed", "duration_ms": N}
      {"cmd":"ping"} -> {"ok":true}
  - Idle memory < 800 MB; model loaded lazily on first use.

Process B — "injector" (Python on Linux for MVP; C# on Windows later):
  - Registers a global push-to-talk hotkey.
  - Sends record_start on key-down, record_stop on key-up.
  - Injects returned text into the focused window.
  - Shows a small tray/indicator state: idle / recording / transcribing / error.

# REPO LAYOUT (create exactly this)
ne-asr/
  README.md
  pyproject.toml
  .gitignore
  src/ne_asr/
    __init__.py
    config.py            # ports, model resolver, paths, hotkey config
    audio.py             # sounddevice capture + ring buffer + VAD gate
    asr.py               # faster-whisper wrapper, model load, transcribe()
    daemon.py            # TCP server, JSON protocol, lifecycle
    protocol.py          # message schemas + validation
    inject/
      __init__.py
      base.py            # Injector interface: inject(text) -> bool
      linux_x11.py       # xdotool + xclip/xsel clipboard path
      linux_wayland.py   # ydotool/wtype + wl-copy path
      linux_detect.py    # session detection (XDG_SESSION_TYPE, WAYLAND_DISPLAY)
    hotkey/
      base.py
      linux_pynput.py    # X11 global hotkey via pynput
      linux_evdev.py     # /dev/input fallback for Wayland (document perms)
    tray.py              # optional status indicator (pystray)
  tests/
    test_protocol.py
    test_model_resolver.py
    test_injection_unit.py   # mocks xdotool/xclip, asserts argv
    test_asr_smoke.py        # runs on a bundled 3s wav, asserts non-empty output
    fixtures/
      sample_nepali_mixed.wav   # you must generate or document how to add one
  scripts/
    run_daemon.sh
    run_injector.sh
    dev_env_probe.sh
  docs/
    LINUX_SETUP.md
    WAYLAND_NOTES.md
    WINDOWS_PORT_PLAN.md

# PHASE 0 — ENVIRONMENT PROBE (do this first, report findings)
Create and run `scripts/dev_env_probe.sh` that prints:
  - `echo $XDG_SESSION_TYPE` and `echo $WAYLAND_DISPLAY`
  - availability of: xdotool, xclip, xsel, wl-copy, ydotool, wtype, wl-paste
  - `groups` output (is user in `input` group for evdev?)
  - PortAudio visibility: python -c "import sounddevice; print(sounddevice.query_devices())"
Then write `docs/LINUX_SETUP.md` documenting which injection backend will be
used on THIS machine and exactly which packages must be installed
(apt commands). DO NOT proceed to Phase 3 until this is documented.

# PHASE 1 — ASR CORE
Implement `audio.py` and `asr.py`:
  - Audio: 16 kHz mono capture, ring buffer, simple energy-based VAD that
    trims leading/trailing silence. No speech -> return empty text, no error.
  - ASR: faster-whisper WhisperModel(device="cpu", compute_type="int8"),
    language=None for auto-detect on mixed speech, beam_size=1,
    condition_on_previous_text=False, vad_filter=False (we do our own VAD).
  - `transcribe(np_float32_16k) -> (text, info)` returning stripped text and
    detected language.
Acceptance tests:
  - `pytest tests/test_asr_smoke.py` passes with a bundled wav fixture and
    produces non-empty Devanagari or Latin text.
  - `python -m ne_asr.asr --file tests/fixtures/sample_nepali_mixed.wav`
    prints the transcript and detected language.
  - Log wall-clock latency for a 5-second clip; record it in README.md.
  If the fixture does not exist, generate a silent 3s wav as a placeholder
  and clearly mark in README that real audio must be added by the user.

# PHASE 2 — DAEMON + PROTOCOL
Implement `daemon.py` + `protocol.py`:
  - asyncio TCP server on 127.0.0.1:8765, newline-delimited JSON.
  - Commands: ping, record_start, record_stop, shutdown.
  - Enforce single concurrent recording; reject with a JSON error otherwise.
  - Graceful shutdown on SIGINT/SIGTERM.
Acceptance tests (must be runnable headless):
  - `pytest tests/test_protocol.py` covers valid/invalid messages.
  - Start daemon, run a script that sends ping and gets ok:true.
  - `printf '{"cmd":"ping"}\n' | nc 127.0.0.1 8765` returns JSON.
  - Kill daemon; confirm port released and no zombie model process.

# PHASE 3 — INJECTION + HOTKEY (LINUX)
Implement `inject/` and `hotkey/` with clear backend selection:
  - Detection: XDG_SESSION_TYPE == "x11" -> linux_x11; "wayland" ->
    linux_wayland. Print a warning if Wayland and ydotool/wtype missing.
  - X11 path: save clipboard via xclip, set clipboard to transcript,
    send Ctrl+V via xdotool key --clearmodifiers ctrl+v, restore clipboard
    after 250 ms. Fallback: xdotool type --clearmodifiers --delay 12 for
    apps where paste is blocked.
  - Wayland path: wl-copy + ydotool key ctrl+v (document that ydotool needs
    the ydotool daemon and /dev/uinput access). wtype as alternative.
  - Hotkey default: Right Alt push-to-talk. X11 via pynput. Wayland: document
    that global hotkeys require evdev with `input` group membership or a
    compositor keybinding; provide `linux_evdev.py` and the exact udev rule.
  - Terminal edge case: detect common terminals (gnome-terminal, konsole,
    alacritty, kitty) by focused window class if detectable, and use
    Ctrl+Shift+V instead of Ctrl+V. If window class detection is not
    possible, document the limitation in WAYLAND_NOTES.md and README.
Acceptance tests:
  - `pytest tests/test_injection_unit.py` asserts the exact argv passed to
    xdotool/xclip/wl-copy for a given transcript (mock subprocess).
  - Manual test script `scripts/manual_inject_test.sh` that: prints
    "Focus a text field in 5 seconds...", sleeps 5, injects
    "नमस्ते hello world", and prints PASS/FAIL instructions for the user.
  - Documented manual test matrix in README: Text Editor, Firefox textarea,
    VS Code editor, Slack/Discord input, gnome-terminal.

# PHASE 4 — END-TO-END MVP
Wire the two processes:
  - `scripts/run_daemon.sh` and `scripts/run_injector.sh`.
  - Injector starts daemon if not running (or fails with clear instruction).
  - Status feedback: print state transitions to stdout and optionally tray
    icon via pystray (import guarded so missing tray deps don't break CLI).
Acceptance test (manual, documented in README):
  - Hold Right Alt, say "म आज office जान्छु", release.
  - Within 5 seconds the mixed-script transcript appears in the focused app.
  - Repeat for: Text Editor, Firefox textarea, VS Code, terminal.
  - Record observed latency and any failures in docs/LINUX_SETUP.md.

# PHASE 5 — WINDOWS PORTABILITY HOOKS (do not build Windows yet)
Create `docs/WINDOWS_PORT_PLAN.md` describing:
  - Which modules are OS-agnostic (audio.py, asr.py, daemon.py, protocol.py).
  - The C# injector replacement for `inject/` using SendInput clipboard-paste
    and WH_KEYBOARD_LL hotkey.
  - The GitHub Actions windows-latest workflow that will PyInstaller-freeze
    the daemon and dotnet-publish the injector.
  - Do NOT write Windows code in this phase. Only the plan document.

# ENGINEERING RULES
- Small, reviewable commits per phase. Never implement Phase N+1 before
  Phase N acceptance tests pass.
- Every subprocess call to xdotool/xclip/wl-copy/ydotool must go through a
  thin wrapper function so tests can mock it. No bare subprocess.run scattered
  in business logic.
- No secrets, no network at runtime, no telemetry.
- All timeouts explicit. All sockets bound to 127.0.0.1 only.
- If a dependency is missing, fail with an actionable message that includes
  the exact apt/pip command to fix it.
- If the selected ASR model repo does not exist or fails to download, do not
  silently switch models; log the failure and surface it to the user.
- When uncertain about a Wayland capability, write a probe script and run it
  instead of assuming.

# DEFINITION OF DONE (Linux MVP)
1. All pytest suites pass on this Ubuntu 26 machine.
2. `scripts/dev_env_probe.sh` output is recorded in docs/LINUX_SETUP.md.
3. Manual end-to-end test succeeds in at least Text Editor and Firefox.
4. README.md contains: install steps, run steps, hotkey config, known
   limitations (Wayland, terminals, elevated windows), measured latency.
5. docs/WINDOWS_PORT_PLAN.md exists and names the exact files to swap.
6. No TODO left in src/ that blocks the four manual test targets.

# FIRST ACTION
Run Phase 0. Print the probe output to me, propose the chosen injection
backend for this machine, and wait for my confirmation before writing any
ASR code.