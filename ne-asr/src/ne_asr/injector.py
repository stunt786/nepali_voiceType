"""Injector process: global push-to-talk hotkey -> asr-daemon -> text injection.

Process B of the two-process architecture:

1. Registers a global push-to-talk hotkey (Right Alt by default).
2. On key-down sends ``record_start`` to the asr-daemon.
3. On key-up sends ``record_stop``, waits for the mixed-script transcript,
   and injects it into the focused window through the selected backend.
4. Prints state transitions to stdout (``idle`` / ``recording`` /
   ``transcribing`` / ``error``) and optionally updates a tray icon.

If the daemon is not already running, the injector starts it (logging to
``~/.cache/ne-asr/daemon.log``) and shuts it down again on exit. Run with
``python -m ne_asr.injector``, ``ne-asr-injector`` or ``scripts/run_injector.sh``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from ne_asr import config, protocol
from ne_asr.config import ConfigError, server_port
from ne_asr.hotkey import HotkeyError, HotkeyListener, create_action_listener
from ne_asr.inject import Injector, InjectorUnavailable, create_injector
from ne_asr.settings import (
    SettingsError,
    effective_shortcut_bindings,
    load_settings,
)
from ne_asr.shortcuts import (
    ACTION_LABELS,
    ACTION_PUSH_TO_TALK,
    ACTION_START_LISTENING,
    ACTION_STOP_LISTENING,
    ACTION_TOGGLE_LISTENING,
    Shortcut,
    summarize_shortcuts,
)

LOGGER = logging.getLogger("ne_asr.injector")

STATE_IDLE = "idle"
STATE_RECORDING = "recording"
STATE_TRANSCRIBING = "transcribing"
STATE_ERROR = "error"

PING_TIMEOUT_S = 1.0
RECORD_START_TIMEOUT_S = 5.0
RECORD_STOP_TIMEOUT_S = 180.0
SHUTDOWN_TIMEOUT_S = 2.0
DAEMON_STARTUP_TIMEOUT_S = 10.0
ERROR_STATE_DISPLAY_S = 3.0
#: How often the controller polls the daemon for a fresh live transcript.
PARTIAL_POLL_INTERVAL_S = 0.75
PARTIAL_POLL_TIMEOUT_S = 3.0

ListenerFactory = Callable[
    [Callable[[], None], Callable[[], None]], HotkeyListener
]
ActionListenerFactory = Callable[
    [Callable[[str], None], Callable[[str], None]], Any
]
SpawnFunction = Callable[[int, Path], subprocess.Popen[Any]]

RECORDING_SOURCE_PUSH_TO_TALK = "push_to_talk"
RECORDING_SOURCE_MANUAL = "manual"


class DaemonClientError(RuntimeError):
    """The daemon could not be reached or returned an error response."""


class DaemonClient:
    """Blocking line-delimited JSON client for the local asr-daemon."""

    def __init__(self, host: str = config.HOST, port: int = config.DEFAULT_PORT) -> None:
        self.host = host
        self.port = port

    def request(
        self,
        message: Mapping[str, Any],
        *,
        timeout: float = 10.0,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        deadline = time.monotonic() + timeout
        payload = protocol.encode_message(message)
        buffer = bytearray()
        target = f"{self.host}:{self.port}"
        try:
            with socket.create_connection(
                (self.host, self.port), timeout=min(2.0, timeout)
            ) as sock:
                sock.settimeout(0.25)
                sock.sendall(payload)
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise DaemonClientError(
                            "Cancelled while waiting for the daemon."
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise DaemonClientError(
                            f"Timed out after {timeout:.1f}s waiting for asr-daemon "
                            f"at {target}. Check the daemon log: "
                            f"{config.cache_root() / 'daemon.log'}"
                        )
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buffer.extend(chunk)
                    if b"\n" in buffer:
                        break
                    if len(buffer) > protocol.MAX_LINE_BYTES:
                        raise DaemonClientError(
                            "Daemon response exceeded the "
                            f"{protocol.MAX_LINE_BYTES}-byte line limit."
                        )
        except socket.timeout as exc:
            raise DaemonClientError(
                f"Timed out connecting to asr-daemon at {target}."
            ) from exc
        except OSError as exc:
            raise DaemonClientError(
                f"Cannot reach asr-daemon at {target}: {exc}. "
                "Start it with: scripts/run_daemon.sh (or let this injector start it)."
            ) from exc

        line = bytes(buffer).split(b"\n", 1)[0].strip()
        if not line:
            raise DaemonClientError(
                f"asr-daemon at {target} closed the connection without replying. "
                f"Check the daemon log: {config.cache_root() / 'daemon.log'}"
            )
        try:
            response = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DaemonClientError(
                f"asr-daemon at {target} sent an invalid JSON response: {exc}"
            ) from exc
        if not isinstance(response, dict):
            raise DaemonClientError(
                f"asr-daemon at {target} sent an unexpected response: {response!r}"
            )
        return response

    def request_ok(
        self,
        message: Mapping[str, Any],
        *,
        timeout: float = 10.0,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        response = self.request(
            message, timeout=timeout, cancel_event=cancel_event
        )
        if not response.get("ok"):
            code = response.get("error", "error")
            detail = response.get("message") or "no details provided"
            raise DaemonClientError(f"asr-daemon error ({code}): {detail}")
        return response

    def ping(self, timeout: float = PING_TIMEOUT_S) -> bool:
        if timeout <= 0:
            return False
        deadline = time.monotonic() + timeout
        remaining = max(0.05, min(timeout, deadline - time.monotonic()))
        try:
            response = self.request(
                {"cmd": protocol.CMD_PING}, timeout=remaining
            )
        except DaemonClientError:
            return False
        return response.get("ok") is True

    def shutdown(self, timeout: float = SHUTDOWN_TIMEOUT_S) -> None:
        self.request_ok({"cmd": protocol.CMD_SHUTDOWN}, timeout=timeout)


def _default_spawn_daemon(port: int, log_path: Path) -> subprocess.Popen[Any]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = open(log_path, "ab", buffering=0)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": log_file,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    try:
        return subprocess.Popen(
            [sys.executable, "-m", "ne_asr.daemon", "--port", str(port)],
            **kwargs,
        )
    finally:
        # The child owns its duplicate of the descriptor.
        log_file.close()


def _read_log_tail(log_path: Path, max_bytes: int = 1200) -> str:
    try:
        data = log_path.read_bytes()
    except OSError:
        return ""
    tail = data[-max_bytes:].decode("utf-8", errors="replace").strip()
    return tail


def ensure_daemon(
    port: int,
    *,
    client: DaemonClient | None = None,
    log_path: Path | None = None,
    spawn: SpawnFunction | None = None,
    startup_timeout: float = DAEMON_STARTUP_TIMEOUT_S,
) -> tuple[bool, subprocess.Popen[Any] | None]:
    """Make sure an asr-daemon answers on ``port``, starting one if needed.

    Returns ``(started_by_us, process)``. When a daemon is already listening,
    returns ``(False, None)`` and leaves it running. Raises
    :class:`DaemonClientError` with the log tail and manual instructions if
    the daemon cannot be started or does not become reachable in time.
    """
    client = client or DaemonClient(port=port)
    if client.ping():
        return False, None

    log_path = log_path or (config.cache_root() / "daemon.log")
    spawn_fn = spawn or _default_spawn_daemon
    try:
        process = spawn_fn(port, log_path)
    except OSError as exc:
        raise DaemonClientError(
            f"Could not launch asr-daemon: {exc}. "
            "Start it manually with: scripts/run_daemon.sh"
        ) from exc

    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        returncode = process.poll()
        if returncode is not None:
            tail = _read_log_tail(log_path)
            raise DaemonClientError(
                f"asr-daemon exited immediately (code {returncode}). "
                + (f"Log ({log_path}):\n{tail}\n" if tail else "")
                + "Is another program using the port? Check: "
                f"ss -ltnp | grep {port}. Start manually with: scripts/run_daemon.sh"
            )
        if client.ping(timeout=0.4):
            return True, process
        time.sleep(0.1)

    with contextlib.suppress(Exception):
        process.terminate()
    tail = _read_log_tail(log_path)
    raise DaemonClientError(
        f"asr-daemon did not answer on 127.0.0.1:{port} within "
        f"{startup_timeout:.1f}s. {('Log: ' + tail + ' ') if tail else ''}"
        "Start it manually with: scripts/run_daemon.sh"
    )


def _stop_owned_daemon(
    client: DaemonClient, process: subprocess.Popen[Any]
) -> None:
    with contextlib.suppress(DaemonClientError):
        client.shutdown(timeout=SHUTDOWN_TIMEOUT_S)
    try:
        process.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        LOGGER.warning(
            "asr-daemon did not exit after the shutdown command; terminating it"
        )
        with contextlib.suppress(Exception):
            process.terminate()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(Exception):
                process.kill()
            with contextlib.suppress(Exception):
                process.wait(timeout=2.0)


class InjectorController:
    """Dictation state machine (idle -> recording -> transcribing -> idle).

    Supports push-to-talk (press and hold), toggle listening, manual start
    and manual stop. ``listener_factory`` is the legacy single-key API; when
    ``action_listener_factory`` is given it receives callbacks for named
    actions (``push_to_talk``, ``toggle_listening``, ``start_listening``,
    ``stop_listening``). Both can be swapped at runtime via
    :meth:`restart_listener` (used by the settings UI).
    """

    def __init__(
        self,
        *,
        client: DaemonClient,
        injector: Injector,
        listener_factory: ListenerFactory | None = None,
        action_listener_factory: ActionListenerFactory | None = None,
        tray: Any | None = None,
        binding_name: str = config.DEFAULT_HOTKEY,
        out: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_state: Callable[[str, str], None] | None = None,
        on_transcript: Callable[[str, str, int], None] | None = None,
        on_partial: Callable[[str, str, int], None] | None = None,
        on_audio_level: Callable[[float], None] | None = None,
    ) -> None:
        self._client = client
        self._injector = injector
        self._listener_factory = listener_factory
        self._action_listener_factory = action_listener_factory
        self._listener: Any | None = None
        self._listener_lock = threading.RLock()
        self.listener_error: Exception | None = None
        self.listener_fallback_active = False
        # Factories of the last listener that started successfully. They are
        # used as a fallback when newly requested shortcuts fail to start, so
        # a failed change never leaves the user without working shortcuts.
        self._last_good_action_factory: ActionListenerFactory | None = None
        self._last_good_single_factory: ListenerFactory | None = None
        self._tray = tray
        self._binding_name = binding_name
        self._out = out or (lambda line: print(line, flush=True))
        self._clock = clock
        self._on_state = on_state
        self._on_transcript = on_transcript
        self._on_partial = on_partial
        self._on_audio_level = on_audio_level
        self._events: queue.Queue[str] = queue.Queue()
        self._stop_event = threading.Event()
        self._error_until: float | None = None
        self._source: str | None = None
        # Live-transcript polling while recording (started only when an
        # ``on_partial`` consumer exists).
        self._partial_stop = threading.Event()
        self._partial_thread: threading.Thread | None = None
        self.state = STATE_IDLE
        self._started = False

    @property
    def state(self) -> str:
        return self._state

    @state.setter
    def state(self, value: str) -> None:
        self._state = value

    @property
    def stop_event(self) -> threading.Event:
        return self._stop_event

    # -- output / state ----------------------------------------------------

    def _emit(self, line: str) -> None:
        try:
            self._out(line)
        except Exception:  # noqa: BLE001 - never let UI output break dictation
            LOGGER.debug("Output callback failed", exc_info=True)

    def set_state(self, state: str, message: str = "") -> None:
        self.state = state
        self._error_until = (
            self._clock() + ERROR_STATE_DISPLAY_S if state == STATE_ERROR else None
        )
        line = f"[state] {state}"
        if message:
            line += f": {message}"
        self._emit(line)
        LOGGER.info("State -> %s%s", state, f" ({message})" if message else "")
        if self._tray is not None:
            with contextlib.suppress(Exception):
                self._tray.set_state(state, message)
        if self._on_state is not None:
            try:
                self._on_state(state, message)
            except Exception:  # noqa: BLE001 - UI callbacks must not break dictation
                LOGGER.debug("State callback failed", exc_info=True)

    def _notify_transcript(
        self, text: str, language: str, duration_ms: int
    ) -> None:
        if self._on_transcript is None:
            return
        try:
            self._on_transcript(text, language, duration_ms)
        except Exception:  # noqa: BLE001
            LOGGER.debug("Transcript callback failed", exc_info=True)

    def _notify_partial(
        self, text: str, language: str, duration_ms: int
    ) -> None:
        # Drop stragglers that arrive after recording ended so a stale live
        # pass can never overwrite the final transcript in the UI.
        if self._on_partial is None or self.state != STATE_RECORDING:
            return
        try:
            self._on_partial(text, language, duration_ms)
        except Exception:  # noqa: BLE001
            LOGGER.debug("Partial callback failed", exc_info=True)

    # -- live partial transcript polling -------------------------------------

    def _start_partial_poller(self) -> None:
        """Poll the daemon for live transcript updates while recording."""
        if (self._on_partial is None and self._on_audio_level is None) or (
            self._on_partial is not None and not config.partials_enabled()
        ):
            return
        thread = self._partial_thread
        if thread is not None and thread.is_alive():
            return
        self._partial_stop.clear()
        thread = threading.Thread(
            target=self._partial_worker, name="ne-asr-partial", daemon=True
        )
        self._partial_thread = thread
        thread.start()

    def _stop_partial_poller(self) -> None:
        self._partial_stop.set()
        thread, self._partial_thread = self._partial_thread, None
        if (
            thread is not None
            and thread.is_alive()
            and threading.current_thread() is not thread
        ):
            thread.join(timeout=2.0)

    def _partial_worker(self) -> None:
        while not self._partial_stop.wait(PARTIAL_POLL_INTERVAL_S):
            if self._stop_event.is_set() or self.state != STATE_RECORDING:
                return
            try:
                response = self._client.request(
                    {"cmd": protocol.CMD_RECORD_PARTIAL},
                    timeout=PARTIAL_POLL_TIMEOUT_S,
                )
            except DaemonClientError as exc:
                LOGGER.debug("Live partial poll failed: %s", exc)
                return
            except Exception:  # noqa: BLE001 - never break dictation
                LOGGER.debug("Live partial poll raised", exc_info=True)
                return
            if not isinstance(response, dict) or not response.get("ok"):
                error = (
                    response.get("error")
                    if isinstance(response, dict)
                    else "invalid response"
                )
                LOGGER.info(
                    "Live partials unavailable (%s); realtime preview disabled",
                    error or "unknown error",
                )
                return
            level = response.get("audio_level", 0.0)
            if isinstance(level, (int, float)) and not isinstance(level, bool):
                if self._on_audio_level is not None:
                    try:
                        self._on_audio_level(max(0.0, min(1.0, float(level))))
                    except Exception:  # noqa: BLE001
                        LOGGER.debug("Audio-level callback failed", exc_info=True)
            if not response.get("partial"):
                continue
            text = response.get("text", "")
            if not isinstance(text, str):
                text = str(text)
            if not text.strip():
                continue
            language = response.get("language", protocol.DEFAULT_LANGUAGE)
            if not isinstance(language, str):
                language = str(language)
            duration_ms = response.get("duration_ms", 0)
            if isinstance(duration_ms, bool) or not isinstance(duration_ms, int):
                duration_ms = 0
            self._notify_partial(text, language, duration_ms)

    def _set_idle(self, message: str = "") -> None:
        self.set_state(STATE_IDLE, message)

    def _maybe_clear_error(self) -> None:
        if (
            self.state == STATE_ERROR
            and self._error_until is not None
            and self._clock() >= self._error_until
        ):
            self._set_idle("ready")

    # -- hotkey callbacks (called from the listener thread) ----------------

    def on_press(self) -> None:
        if self._stop_event.is_set():
            return
        if self.state != STATE_IDLE:
            LOGGER.info(
                "Ignoring hotkey press while state is %s", self.state
            )
            return
        self._events.put("press")

    def on_release(self) -> None:
        if self._stop_event.is_set():
            return
        # Always enqueue: the press may still be queued just before this
        # release (very short taps), and handle_release ignores states other
        # than "recording".
        self._events.put("release")

    def on_action_down(self, action: str) -> None:
        """Dispatch a shortcut action pressed edge from the listener thread."""
        if self._stop_event.is_set():
            return
        if action == ACTION_PUSH_TO_TALK:
            self.on_press()
        elif action == ACTION_TOGGLE_LISTENING:
            self._events.put("toggle")
        elif action == ACTION_START_LISTENING:
            self._events.put("start")
        elif action == ACTION_STOP_LISTENING:
            self._events.put("stop_listening")
        else:
            LOGGER.warning("Ignoring unknown shortcut action %r", action)

    def on_action_up(self, action: str) -> None:
        """Dispatch a shortcut action released edge from the listener thread."""
        if self._stop_event.is_set():
            return
        if action == ACTION_PUSH_TO_TALK:
            self.on_release()

    def request_start(self) -> None:
        """Queue a Start Listening request (UI button)."""
        self._events.put("start")

    def request_toggle(self) -> None:
        """Queue a Toggle Listening request."""
        self._events.put("toggle")

    def request_stop_listening(self, *, inject: bool = True) -> None:
        """Queue a Stop Listening request.

        ``inject=False`` is used by the desktop UI's Stop button: the
        transcript is shown in the UI instead of being pasted into the window
        that has focus (which is the UI itself after clicking the button).
        Global shortcuts use the default ``inject=True``.
        """
        self._events.put("stop_listening" if inject else "stop_preview")

    def request_stop(self, reason: str = "requested") -> None:
        if not self._stop_event.is_set():
            LOGGER.info("Stop requested (%s)", reason)
        self._stop_event.set()
        self._events.put("stop")

    # -- state machine -----------------------------------------------------

    def _begin_recording(self, source: str, message: str) -> None:
        if self.state != STATE_IDLE:
            return
        self._source = None
        try:
            self._client.request_ok(
                {"cmd": protocol.CMD_RECORD_START},
                timeout=RECORD_START_TIMEOUT_S,
                cancel_event=self._stop_event,
            )
        except DaemonClientError as exc:
            if not self._stop_event.is_set():
                self.set_state(STATE_ERROR, str(exc))
            return
        self._source = source
        self.set_state(STATE_RECORDING, message)
        self._start_partial_poller()

    def handle_press(self) -> None:
        """Start push-to-talk recording (runs on the controller thread)."""
        self._begin_recording(
            RECORDING_SOURCE_PUSH_TO_TALK,
            "listening; release the hotkey to stop",
        )

    def handle_start_listening(self) -> None:
        """Start listening without requiring a held key (button/shortcut)."""
        self._begin_recording(
            RECORDING_SOURCE_MANUAL,
            "listening; press Stop listening or your stop shortcut",
        )

    def handle_toggle_listening(self, *, inject: bool = True) -> None:
        """Start if idle; stop and transcribe if currently recording."""
        if self.state == STATE_IDLE:
            self.handle_start_listening()
        elif self.state == STATE_RECORDING:
            self._finish_recording(inject=inject)
        else:
            LOGGER.info("Ignoring toggle while state is %s", self.state)

    def handle_stop_listening(self, *, inject: bool = True) -> None:
        """Stop an active manual/toggle recording and transcribe."""
        if self.state == STATE_RECORDING:
            self._finish_recording(inject=inject)

    def handle_release(self) -> None:
        """Stop push-to-talk recording when its key is released."""
        if (
            self.state != STATE_RECORDING
            or self._source != RECORDING_SOURCE_PUSH_TO_TALK
        ):
            return
        self._finish_recording()

    def _finish_recording(self, *, inject: bool = True) -> None:
        """Send record_stop, then inject (or only report) the transcript."""
        if self.state != STATE_RECORDING:
            return
        self._source = None
        self._stop_partial_poller()
        self.set_state(STATE_TRANSCRIBING, "waiting for transcript")
        try:
            response = self._client.request_ok(
                {"cmd": protocol.CMD_RECORD_STOP},
                timeout=RECORD_STOP_TIMEOUT_S,
                cancel_event=self._stop_event,
            )
        except DaemonClientError as exc:
            if not self._stop_event.is_set():
                self.set_state(STATE_ERROR, str(exc))
            return
        if self._stop_event.is_set():
            return

        text = response.get("text", "")
        if not isinstance(text, str):
            text = str(text)
        language = response.get("language", protocol.DEFAULT_LANGUAGE)
        if not isinstance(language, str):
            language = str(language)
        duration_ms = response.get("duration_ms", 0)
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int):
            duration_ms = 0
        self._notify_transcript(text, language, duration_ms)
        if not text.strip():
            self._emit(
                "No speech detected; nothing injected."
                if inject
                else "No speech detected."
            )
            self._set_idle("no speech")
            return

        self._emit(f"Transcript [{language}]: {text}")
        if not inject:
            self._emit(
                "Transcript shown in the UI; not inserted into the focused window."
            )
            self._set_idle(f"transcript ready ({len(text)} characters, not inserted)")
            return
        try:
            injected = self._injector.inject(text)
        except Exception as exc:  # noqa: BLE001 - keep the injector alive
            LOGGER.exception("Injection raised an exception")
            injected = False
            self._emit(f"Injection error: {exc}")
        if not injected:
            self.set_state(
                STATE_ERROR,
                "injection failed; see the messages above for the exact fix",
            )
            return
        self._set_idle(f"inserted {len(text)} characters")

    def _handle_event(self, event: str) -> None:
        if event == "press":
            self.handle_press()
        elif event == "release":
            self.handle_release()
        elif event == "start":
            self.handle_start_listening()
        elif event == "toggle":
            self.handle_toggle_listening()
        elif event == "stop_listening":
            self.handle_stop_listening()
        elif event == "stop_preview":
            self.handle_stop_listening(inject=False)

    # -- lifecycle ---------------------------------------------------------

    def _create_listener(self) -> Any | None:
        if self._action_listener_factory is not None:
            return self._action_listener_factory(
                self.on_action_down, self.on_action_up
            )
        if self._listener_factory is not None:
            return self._listener_factory(self.on_press, self.on_release)
        return None

    def _start_listener_locked(self) -> None:
        listener = self._create_listener()
        if listener is not None:
            listener.start()
            self._listener = listener

    def _stop_listener_locked(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            with contextlib.suppress(Exception):
                listener.stop()

    def _remember_last_good_locked(self) -> None:
        """Record the configured factories after they started successfully."""
        if self._action_listener_factory is not None:
            self._last_good_action_factory = self._action_listener_factory
            self._last_good_single_factory = None
        elif self._listener_factory is not None:
            self._last_good_action_factory = None
            self._last_good_single_factory = self._listener_factory
        else:
            self._last_good_action_factory = None
            self._last_good_single_factory = None

    def _start_fallback_listener_locked(
        self,
        action_factory: ActionListenerFactory | None,
        single_factory: ListenerFactory | None,
    ) -> bool:
        """Best-effort restart of a previous good listener.

        This does not change the configured factories, so a later
        ``restart_listener(None)`` retries the newly requested shortcuts.
        """
        listener: Any | None = None
        if action_factory is not None:
            listener = action_factory(self.on_action_down, self.on_action_up)
        elif single_factory is not None:
            listener = single_factory(self.on_press, self.on_release)
        if listener is None:
            return False
        listener.start()
        self._listener = listener
        return True

    def start(self, *, strict_hotkey: bool = True) -> None:
        if self._started:
            return
        self._started = True
        self.listener_error = None
        self.listener_fallback_active = False
        with self._listener_lock:
            try:
                self._start_listener_locked()
            except HotkeyError as exc:
                self.listener_error = exc
                self._stop_listener_locked()
                if strict_hotkey:
                    self._started = False
                    raise
                LOGGER.warning("Shortcut listener unavailable: %s", exc)
                self._emit(f"Shortcut listener unavailable: {exc}")
            else:
                self._remember_last_good_locked()
        if self._tray is not None:
            with contextlib.suppress(Exception):
                self._tray.start()
        self.set_state(STATE_IDLE, "ready")

    def suspend_listener(self) -> None:
        """Stop listening for shortcuts temporarily (e.g. while recording one)."""
        with self._listener_lock:
            self._stop_listener_locked()

    def restart_listener(
        self,
        action_listener_factory: ActionListenerFactory | None = None,
        *,
        strict: bool = True,
    ) -> None:
        """Swap/reload the shortcut listener.

        With ``action_listener_factory=None`` the current factory is restarted
        (useful to resume after :meth:`suspend_listener` or retry a failed
        change). With a new factory, that factory becomes current even if it
        fails to start: the last known-good listener is restarted as a
        fallback so dictation shortcuts keep working and
        ``listener_fallback_active`` is set. A later ``restart_listener(None)``
        retries the requested shortcuts and restores the fallback again if
        they still fail. When ``strict`` is true the ``HotkeyError`` is
        re-raised.
        """
        with self._listener_lock:
            replacing = action_listener_factory is not None
            if replacing:
                self._action_listener_factory = action_listener_factory
            fallback_action = self._last_good_action_factory
            fallback_single = self._last_good_single_factory
            self._stop_listener_locked()
            self.listener_error = None
            self.listener_fallback_active = False
            try:
                self._start_listener_locked()
            except HotkeyError as exc:
                self.listener_error = exc
                fallback_is_target = (
                    fallback_action is self._action_listener_factory
                    and fallback_single is self._listener_factory
                )
                if (
                    fallback_action is not None or fallback_single is not None
                ) and not fallback_is_target:
                    try:
                        self.listener_fallback_active = (
                            self._start_fallback_listener_locked(
                                fallback_action, fallback_single
                            )
                        )
                    except HotkeyError as restore_exc:
                        LOGGER.warning(
                            "Previous shortcut listener could not be restarted: %s",
                            restore_exc,
                        )
                if self.listener_fallback_active:
                    LOGGER.warning(
                        "New shortcuts unavailable (%s); previous shortcuts remain active",
                        exc,
                    )
                    self._emit(
                        f"Could not apply new shortcuts ({exc}); "
                        "previous shortcuts remain active."
                    )
                else:
                    LOGGER.warning("Shortcut listener unavailable: %s", exc)
                    self._emit(f"Shortcut listener unavailable: {exc}")
                if strict:
                    raise
            else:
                self._remember_last_good_locked()

    def run(self) -> None:
        """Process hotkey events until stopped (normally on the main thread)."""
        previous_handlers: dict[int, Any] = {}
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    previous_handlers[sig] = signal.getsignal(sig)
                    signal.signal(
                        sig, lambda signum, _frame: self.request_stop(
                            signal.Signals(signum).name
                        )
                    )
                except (ValueError, OSError, RuntimeError):
                    pass
        try:
            while not self._stop_event.is_set():
                try:
                    event = self._events.get(timeout=0.1)
                except queue.Empty:
                    self._maybe_clear_error()
                    continue
                if event == "stop":
                    break
                self._handle_event(event)
                self._maybe_clear_error()
        finally:
            for sig, handler in previous_handlers.items():
                with contextlib.suppress(ValueError, OSError, RuntimeError):
                    signal.signal(sig, handler)

    def stop(self) -> None:
        self._stop_event.set()
        self._events.put("stop")
        self._stop_partial_poller()
        with self._listener_lock:
            self._stop_listener_locked()
        if self._tray is not None:
            with contextlib.suppress(Exception):
                self._tray.stop()
        self._started = False


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ne-asr-injector",
        description=(
            "Dictation injector with configurable global shortcuts. Default: "
            "hold Right Alt for push-to-talk, Ctrl+Alt+Space to toggle, F9 to "
            "start and F10 to stop. Records via asr-daemon and injects the "
            "mixed Nepali/English transcript into the focused window."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="TCP port of asr-daemon on 127.0.0.1 (default: $NE_ASR_PORT or 8765).",
    )
    parser.add_argument(
        "--no-tray",
        action="store_true",
        help="Disable the optional tray indicator (stdout state only).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check hotkey/injector/daemon configuration and exit (does not start anything).",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Enable debug logging."
    )
    return parser


def _resolve_port(raw: int | None) -> int:
    port = raw if raw is not None else server_port()
    if not 1 <= port <= 65535:
        raise ConfigError(f"port must be between 1 and 65535, got {port}.")
    return port


def _preflight(
    port: int, shortcuts: Mapping[str, Shortcut | None]
) -> tuple[bool, str]:
    """Check shortcut bindings, injection backend, and whether daemon is up."""
    from ne_asr.inject import detect_session

    session = detect_session()
    ptt = shortcuts.get(ACTION_PUSH_TO_TALK)
    print(f"hotkey: {ptt.text if ptt else 'unassigned'}")
    print(f"shortcuts: {summarize_shortcuts(shortcuts)}")
    print(f"session: {session.session_type} (desktop={session.desktop})")
    try:
        injector = create_injector()
    except InjectorUnavailable as exc:
        print(f"injector: FAIL - {exc}")
        return False, "injector"
    available, reason = injector.is_available()
    if not available:
        print(f"injector ({injector.name}): FAIL - {reason}")
        return False, "injector"
    print(f"injector ({injector.name}): OK")
    client = DaemonClient(port=port)
    if client.ping():
        print(f"asr-daemon 127.0.0.1:{port}: OK (running)")
    else:
        print(
            f"asr-daemon 127.0.0.1:{port}: not running yet "
            "(the injector will start it automatically)"
        )
    return True, ""


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        port = _resolve_port(args.port)
        settings = load_settings()
        shortcuts = effective_shortcut_bindings(settings)
    except (ConfigError, SettingsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.check:
        ok, _which = _preflight(port, shortcuts)
        return 0 if ok else 1

    try:
        injector = create_injector()
    except InjectorUnavailable as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    available, reason = injector.is_available()
    if not available:
        print(f"error: {reason}", file=sys.stderr)
        return 2

    client = DaemonClient(port=port)
    owned_daemon = False
    daemon_process: subprocess.Popen[Any] | None = None
    app: InjectorController | None = None
    exit_code = 0
    try:
        owned_daemon, daemon_process = ensure_daemon(port, client=client)
        if owned_daemon:
            print(
                f"Started asr-daemon on 127.0.0.1:{port} "
                f"(log: {config.cache_root() / 'daemon.log'})",
                flush=True,
            )

        app_holder: list[InjectorController] = []

        def _tray_quit() -> None:
            if app_holder:
                app_holder[0].request_stop("tray Quit")

        tray = None
        ptt = shortcuts.get(ACTION_PUSH_TO_TALK)
        if not args.no_tray:
            from ne_asr.tray import create_tray

            tray = create_tray(
                hotkey_name=ptt.text if ptt is not None else "unassigned",
                on_quit=_tray_quit,
            )

        def action_listener_factory(on_action_down, on_action_up):
            return create_action_listener(
                shortcuts,
                on_action_down=on_action_down,
                on_action_up=on_action_up,
            )

        app = InjectorController(
            client=client,
            injector=injector,
            action_listener_factory=action_listener_factory,
            tray=tray,
            binding_name=ptt.text if ptt is not None else "unassigned",
        )
        app_holder.append(app)
        app.start()
        shortcut_text = ", ".join(
            f"{ACTION_LABELS[action]} = "
            f"{shortcuts[action].label if shortcuts.get(action) else 'Unassigned'}"
            for action in shortcuts
        )
        print(
            f"ne-asr injector ready. Shortcuts: {shortcut_text}. "
            "Press Ctrl+C to quit.",
            flush=True,
        )
        app.run()
    except HotkeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        exit_code = 2
    except DaemonClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        exit_code = 1
    finally:
        if app is not None:
            if owned_daemon and app.state == STATE_RECORDING:
                # The daemon shutdown below aborts the recording.
                pass
            elif not owned_daemon and app.state == STATE_RECORDING:
                # Leave a pre-existing daemon ready for the next recording.
                with contextlib.suppress(DaemonClientError):
                    client.request(
                        {"cmd": protocol.CMD_RECORD_STOP}, timeout=1.0
                    )
            app.stop()
        if owned_daemon and daemon_process is not None:
            _stop_owned_daemon(client, daemon_process)
        elif owned_daemon and daemon_process is None:
            with contextlib.suppress(DaemonClientError):
                client.shutdown(timeout=SHUTDOWN_TIMEOUT_S)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
