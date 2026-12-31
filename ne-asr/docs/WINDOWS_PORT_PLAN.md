# Windows Port Plan (design only — no Windows code in the Linux MVP)

The Linux MVP is deliberately split into two processes talking over a
line-delimited JSON TCP protocol on loopback. Only the *injector* process is
platform-specific. The ASR daemon and its protocol are reused unchanged on
Windows.

## 1. Modules that stay OS-agnostic (reuse as-is)

| File | Why it ports directly | Windows notes |
| --- | --- | --- |
| `src/ne_asr/audio.py` | `sounddevice` (PortAudio) + NumPy; 16 kHz mono float32 ring buffer and energy VAD | `sounddevice` ships PortAudio wheels on Windows. WASAPI/MME devices appear through the same API. Map capture errors to Windows wording (no `libportaudio2` apt hint). |
| `src/ne_asr/asr.py` | `faster-whisper` + CTranslate2, CPU int8, `language=None`, `beam_size=1`, `condition_on_previous_text=False`, `vad_filter=False` | Same wheels exist for Windows (`ctranslate2`, `faster-whisper`, `av`, `onnxruntime`). Use `cpu_threads` from `os.cpu_count()`. |
| `src/ne_asr/config.py` | Model resolver order and cache paths | `cache_root()` already returns `%LOCALAPPDATA%\ne-asr` when `sys.platform` starts with `win` (override: `NE_ASR_CACHE_DIR`). Add Windows wording to error messages only. |
| `src/ne_asr/daemon.py` | asyncio TCP server on `127.0.0.1:8765`, line-delimited JSON, lazy model load, single recording, graceful shutdown | `SIGINT`/`SIGTERM` handling is POSIX; the `serve_forever()` signal registration already falls back when `loop.add_signal_handler` is unavailable. Windows needs a `CTRL_C_EVENT`/`CTRL_BREAK_EVENT` path (or rely on the `shutdown` protocol command and `Console.CancelKeyPress` in the C# injector). |
| `src/ne_asr/protocol.py` | Pure JSON validation and response builders | No OS dependencies. Keep the exact same commands (`ping`, `record_start`, `record_stop`, `shutdown`) and language labels (`ne`, `en`, `mixed`). |

Files that are replaced or become platform-selected (see table in §2):
`src/ne_asr/inject/*`, `src/ne_asr/hotkey/*`, and the injector process main
(`src/ne_asr/injector.py` + `tray.py`).

`tests/test_model_resolver.py`, `tests/test_protocol.py`, the daemon tests and
`tests/test_asr_smoke.py` run on Windows with `pytest`. The injection unit
tests stay Linux-only; the C# injector gets its own xUnit tests.

## 2. Exact files to swap

| Linux MVP file | Windows replacement | Notes |
| --- | --- | --- |
| `src/ne_asr/inject/base.py` | C# `Injector/Interfaces/IInjector.cs` | Same contract: `bool Inject(string text)`. |
| `src/ne_asr/inject/linux_x11.py` | C# `Injector/Windows/WindowsSendInputInjector.cs` | Clipboard paste via Win32 `SendInput`. |
| `src/ne_asr/inject/linux_wayland.py` | same C# injector (shared) | No Wayland equivalent needed. |
| `src/ne_asr/inject/linux_detect.py` | C# `Injector/Platform/WindowsSession.cs` | Single Windows backend; no session detection. |
| `src/ne_asr/inject/__init__.py` | C# DI/composition root | Selects the Windows injector. |
| `src/ne_asr/hotkey/linux_pynput.py` | C# `Injector/Hotkey/LowLevelKeyboardHook.cs` | `WH_KEYBOARD_LL` with a Win32 message loop. |
| `src/ne_asr/hotkey/linux_evdev.py` | removed on Windows | Low-level hook works globally without special group permissions. |
| `src/ne_asr/hotkey/base.py` | C# `Injector/Hotkey/IHotkeyListener.cs` | Press/release callbacks, auto-repeat dedupe. |
| `src/ne_asr/hotkey/__init__.py` | C# composition | Always uses the low-level hook. |
| `src/ne_asr/injector.py` | C# `Injector/Program.cs` + `DaemonClient.cs` + `StateMachine.cs` | Same logic: ensure daemon, send JSON commands, inject transcript, emit state changes. |
| `src/ne_asr/tray.py` | C# `Injector/Tray/NotifyIconStatus.cs` | `System.Windows.Forms.NotifyIcon` / WinUI tray icon with the same four states. |
| `scripts/run_daemon.sh`, `run_injector.sh` | `scripts/run_daemon.ps1` / published `.exe` | Dev convenience; shipped artifacts are frozen executables. |

The Python `injector.py`, `tray.py`, `inject/` and `hotkey/` packages can stay
in the repo unchanged for Linux; packaging for Windows excludes them.

## 3. C# injector design

Target: .NET 8 (`net8.0-windows`), WPF/WinForms not required beyond
`System.Windows.Forms.NotifyIcon` and P/Invoke.

### 3.1 Clipboard paste with `SendInput`

`WindowsSendInputInjector.Inject(string text)`:

1. **Save clipboard** (best effort): open the clipboard on an STA thread with
   retry (another process may hold it), read `CF_UNICODETEXT` if present.
   Restoring non-text formats is out of scope (same plain-text limitation as
   Linux).
2. **Set clipboard** to the transcript: `OpenClipboard` / `EmptyClipboard` /
   `SetClipboardData(CF_UNICODETEXT, ...)` / `CloseClipboard`, or
   `System.Windows.Forms.Clipboard.SetText` on an STA thread with retry
   (clipboard can be locked by other apps; retry 5–10 times with 20 ms sleeps
   and a hard timeout).
3. **Send paste shortcut** with `SendInput`:
   - `INPUT` array of `KEYBDINPUT` events: `VK_CONTROL` down, `'V'` down,
     `'V'` up, `VK_CONTROL` up.
   - No `KEYEVENTF_SCANCODE` needed; `SendInput` with virtual keys is
     keyboard-layout independent for Ctrl+V.
   - Return `false` if `SendInput` returns fewer events than requested.
4. **Wait ~250 ms**, then restore the previous clipboard text with the same
   retry logic (mirrors `CLIPBOARD_RESTORE_DELAY_S = 0.25` on Linux).

Terminal edge case: Windows Terminal / PowerShell / cmd paste with Ctrl+V in
current Windows 10/11 builds, but legacy `conhost` consoles use Ctrl+V too
since Windows 10 1809; keep a config flag `NE_ASR_WINDOWS_FORCE_TYPE=1` that
uses `keybd_event`/`SendInput` with `KEYEVENTF_UNICODE` per UTF-16 code unit
(handles Devanagari and emoji via surrogate pairs) as a fallback for apps
where paste is blocked. This replaces `xdotool type` / `wtype`.

Limitations to document: elevated (Administrator) windows reject input from a
non-elevated process due to UIPI; clipboard history/cloud sync should be
disabled for privacy if desired; clipboard restore is text-only.

### 3.2 Global push-to-talk via `WH_KEYBOARD_LL`

`LowLevelKeyboardHook`:

- Install with `SetWindowsHookEx(WH_KEYBOARD_LL, hookProc, GetModuleHandle(null), 0)`
  on a dedicated thread running a classic message loop
  (`GetMessage`/`TranslateMessage`/`DispatchMessage`).
- Hook callback: `KBDLLHOOKSTRUCT` gives `vkCode`, `scanCode`, `flags`.
  - Target key: Right Alt = `VK_RMENU` (`0xA5`). Prefer distinguishing Left vs
    Right via `vkCode == VK_RMENU` (or `scanCode` + `LLKHF_EXTENDED`).
  - Ignore injected events (`flags & LLKHF_INJECTED`) so our own `SendInput`
    paste/typing never feeds back into the hotkey.
  - On `WM_KEYDOWN` (not auto-repeat: check an internal `isDown` flag), invoke
    `onPress`; on `WM_KEYUP`, invoke `onRelease`. `CallNextHookEx` always so
    AltGr continues to work; optionally swallow the key with return `1` if the
    product decides Right Alt should be dedicated to dictation.
- Low-level hooks run on the installing thread; keep the callback fast (queue
  events to the state machine thread, never block on TCP).
- If the hook install fails, show an actionable error and exit (no special
  permissions are needed unless the foreground app is elevated).

### 3.3 IPC and process lifecycle

- The C# `DaemonClient` speaks the identical protocol: connect to
  `127.0.0.1:<port>` (default 8765, `NE_ASR_PORT`), write one UTF-8 JSON line,
  read one line with a deadline (`record_start` 5 s, `record_stop` 180 s),
  and support cancellation.
- Auto-start the daemon (`ne-asr-daemon.exe --port <port>`) if `ping` fails,
  redirecting output to `%LOCALAPPDATA%\ne-asr\daemon.log`; if the injector
  started it, send `shutdown` and wait on exit. Keep this identical to
  `ensure_daemon()` in `src/ne_asr/injector.py`.
- State machine and stdout messages mirror Linux: `idle`, `recording`,
  `transcribing`, `error`; transcript printed as `Transcript [lang]: ...`.
- The daemon must be launched with `PYTHONUTF8=1` (or frozen with UTF-8
  console handling) so Devanagari never hits a legacy code page. The protocol
  itself is UTF-8 JSON (`ensure_ascii=False`).

## 4. Packaging

### 4.1 Daemon: PyInstaller

Build on `windows-latest` with Python 3.12/3.13 (faster-whisper wheels).

```
pyinstaller --noconfirm --clean --onefile --name ne-asr-daemon ^
  --collect-all faster_whisper ^
  --collect-all ctranslate2 ^
  --collect-all av ^
  --collect-all onnxruntime ^
  --collect-all tokenizers ^
  --collect-submodules ne_asr ^
  packaging/daemon_entry.py
```

`packaging/daemon_entry.py` is a 3-line entry (`from ne_asr.daemon import
main; raise SystemExit(main())`). Expected hidden-data issues to verify on the
first Windows build: `ctranslate2` DLLs, `av` FFmpeg DLLs, `onnxruntime`
providers, and `tokenizers` native module. A `--onedir` build is a valid
fallback if startup time of `--onefile` is too slow. Model weights are **not**
bundled; the resolver downloads to `%LOCALAPPDATA%\ne-asr\models` on first
use and then works offline (`NE_ASR_MODEL_PATH` can point at a local folder).

### 4.2 Injector: dotnet publish

```
dotnet publish injector/NeAsr.Injector.csproj -c Release -r win-x64 ^
  --self-contained true -p:PublishSingleFile=true ^
  -p:IncludeNativeLibrariesForSelfExtract=true -o dist/injector
```

Artifacts: `dist/ne-asr-daemon.exe`, `dist/NeAsr.Injector.exe`, the two shell
scripts for dev use, and docs. Code signing is out of scope but should be
planned to avoid SmartScreen warnings.

## 5. GitHub Actions `windows-latest` workflow (planned)

File: `.github/workflows/windows.yml` (created in the Windows phase).

```yaml
name: windows-build
on:
  push:
    branches: [main]
  pull_request:
  workflow_dispatch:

jobs:
  test-and-build:
    runs-on: windows-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Install Python deps
        run: |
          python -m pip install --upgrade pip
          python -m pip install -e ".[dev]"
          python -m pip install pyinstaller
      - name: Run Python tests (OS-agnostic suites)
        run: >
          pytest tests/test_protocol.py tests/test_model_resolver.py
          tests/test_audio.py tests/test_daemon.py tests/test_injector.py
      - name: Install .NET
        uses: actions/setup-dotnet@v4
        with:
          dotnet-version: "8.0.x"
      - name: Test C# injector
        run: dotnet test injector/NeAsr.Injector.Tests/NeAsr.Injector.Tests.csproj -c Release
      - name: Freeze Python daemon with PyInstaller
        run: pyinstaller packaging/ne-asr-daemon.spec
      - name: Publish C# injector
        run: >
          dotnet publish injector/NeAsr.Injector.csproj -c Release -r win-x64
          --self-contained true -p:PublishSingleFile=true
          -p:IncludeNativeLibrariesForSelfExtract=true -o dist/injector
      - name: Smoke test frozen daemon
        shell: pwsh
        run: |
          $p = Start-Process -FilePath dist/ne-asr-daemon.exe -ArgumentList "--port","18765" -PassThru
          Start-Sleep -Seconds 3
          # send ping via .NET TcpClient or a small Python client, assert {"ok":true}
          # then send shutdown and wait for exit
      - uses: actions/upload-artifact@v4
        with:
          name: ne-asr-windows-x64
          path: |
            dist/ne-asr-daemon.exe
            dist/injector/NeAsr.Injector.exe
```

CI does not download the ASR model; the smoke test only exercises `ping` /
`shutdown` (lazy model load). A separate optional nightly job can run
`tests/test_asr_smoke.py` with the HF cache.

## 6. Windows-phase task list

1. Port `inject` + `hotkey` to the C# injector (SendInput + WH_KEYBOARD_LL).
2. Add Windows wording to audio/daemon error messages; verify SIGINT fallback
   and `CTRL_C_EVENT` behavior.
3. Add C# unit tests for clipboard retry, key event sequences, and hook event
   filtering; manual test matrix on Windows 11 (Notepad, browser textarea,
   VS Code, Windows Terminal).
4. Add PyInstaller spec and PowerShell run scripts; verify on a clean VM
   without Python installed, first-run model download, then offline restart.
5. Add the GitHub Actions workflow above and attach signed artifacts.

No Windows source files are added in the Linux MVP; this document is the
contract for the port.
