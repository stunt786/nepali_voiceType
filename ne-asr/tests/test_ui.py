"""Tests for the GTK4 control panel (UI logic, microphone flow, shortcuts).

Most tests need a real display for GTK4. They are marked ``ui`` and skip
automatically when no display is available; run them headless with::

    xvfb-run -a .venv/bin/pytest -q -m ui
"""

from __future__ import annotations

import contextlib
import itertools
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from ne_asr import protocol, ui
from ne_asr.audio import MicrophoneProbe
from ne_asr.injector import (
    STATE_ERROR,
    STATE_IDLE,
    STATE_RECORDING,
    DaemonClientError,
)
from ne_asr.settings import load_settings
from ne_asr.shortcuts import (
    ACTION_PUSH_TO_TALK,
    ACTION_START_LISTENING,
    ACTION_STOP_LISTENING,
    ACTION_TOGGLE_LISTENING,
    DEFAULT_SHORTCUT_TEXTS,
    parse_shortcut,
)

pytestmark = pytest.mark.ui

_APP_COUNTER = itertools.count(1)


# ---------------------------------------------------------------------------
# Fakes and helpers
# ---------------------------------------------------------------------------


class FakeDaemonClient:
    def __init__(
        self,
        port: int,
        *,
        transcript: str = "नमस्ते hello",
        language: str = "mixed",
        duration_ms: int = 1234,
    ) -> None:
        self.port = port
        self.transcript = transcript
        self.language = language
        self.duration_ms = duration_ms
        self.calls: list[dict[str, Any]] = []
        self.partial_calls: list[dict[str, Any]] = []
        self.partial_response: dict[str, Any] = {"ok": True, "partial": False}
        self.shutdown_calls: list[float] = []

    def request_ok(self, message, *, timeout=10.0, cancel_event=None):
        self.calls.append(dict(message))
        cmd = message.get("cmd")
        if cmd == protocol.CMD_RECORD_START:
            return {"ok": True}
        if cmd == protocol.CMD_RECORD_STOP:
            return {
                "ok": True,
                "text": self.transcript,
                "language": self.language,
                "duration_ms": self.duration_ms,
            }
        raise AssertionError(f"unexpected daemon command {cmd!r}")

    def request(self, message, *, timeout=10.0, cancel_event=None):
        cmd = message.get("cmd")
        if cmd == protocol.CMD_RECORD_PARTIAL:
            # Live-transcript polls are tracked separately so assertions about
            # the record_start/record_stop flow stay deterministic.
            self.partial_calls.append(dict(message))
            return dict(self.partial_response)
        self.calls.append(dict(message))
        return {"ok": True}

    def ping(self, timeout: float = 1.0) -> bool:
        return True

    def shutdown(self, timeout: float = 2.0) -> None:
        self.shutdown_calls.append(timeout)

    @property
    def commands(self) -> list[str]:
        return [call["cmd"] for call in self.calls]


class FakeInjector:
    name = "fake"

    def __init__(self, available: tuple[bool, str] = (True, "")) -> None:
        self.available = available
        self.injected: list[str] = []

    def is_available(self) -> tuple[bool, str]:
        return self.available

    def inject(self, text: str) -> bool:
        self.injected.append(text)
        return True


class FakeActionListener:
    def __init__(self, shortcuts, on_action_down, on_action_up) -> None:
        self.shortcuts = dict(shortcuts)
        self.on_action_down = on_action_down
        self.on_action_up = on_action_up
        self.started = False
        self.stop_calls = 0

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stop_calls += 1


def make_listener_builder(fail_when=None):
    """Build a fake action-listener builder.

    ``fail_when(snapshot, call_index) -> bool`` can make selected builds raise
    :class:`~ne_asr.hotkey.HotkeyError` to exercise fallback/retry paths.
    """
    from ne_asr.hotkey import HotkeyError

    instances: list[FakeActionListener] = []
    calls: list[dict[str, Any]] = []

    def builder(shortcuts, *, on_action_down, on_action_up):
        snapshot = dict(shortcuts)
        call_index = len(calls)
        calls.append(snapshot)
        if fail_when is not None and fail_when(snapshot, call_index):
            raise HotkeyError("simulated shortcut listener failure")
        listener = FakeActionListener(snapshot, on_action_down, on_action_up)
        instances.append(listener)
        return listener

    builder.instances = instances  # type: ignore[attr-defined]
    builder.calls = calls  # type: ignore[attr-defined]
    return builder


class FakeProcess:
    def __init__(self) -> None:
        self.wait_calls: list[float | None] = []
        self.terminated = False

    def poll(self):
        return None

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        return 0

    def terminate(self) -> None:
        self.terminated = True


def good_probe() -> MicrophoneProbe:
    return MicrophoneProbe(
        ok=True,
        device_name="Test Mic",
        device_index=4,
        sample_rate=16000,
        frames=5600,
        rms=0.05,
        peak=0.2,
    )


def pump(predicate=lambda: False, timeout: float = 4.0) -> bool:
    """Run pending GLib main-context work until predicate is true."""
    ctx = ui.GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        if predicate():
            return True
        time.sleep(0.01)
    while ctx.pending():
        ctx.iteration(False)
    return bool(predicate())


def text_of(text_view) -> str:
    buffer = text_view.get_buffer()
    return buffer.get_text(
        buffer.get_start_iter(), buffer.get_end_iter(), False
    )


@pytest.fixture(scope="session")
def gtk_display_available() -> None:
    if ui.Gtk is None or ui.Gdk is None or ui.GLib is None:
        pytest.skip(f"GTK4/PyGObject not available: {ui.GTK_IMPORT_ERROR}")
    if ui.Gdk.Display.get_default() is None:
        pytest.skip(
            "No GTK display available. Run under a desktop session or: "
            "xvfb-run -a .venv/bin/pytest -q -m ui"
        )


@pytest.fixture
def gtk_app(gtk_display_available):
    # Each registered GApplication exports its own D-Bus object path, so use a
    # unique ID per test even with G_APPLICATION_NON_UNIQUE.
    app = ui.Gtk.Application(
        application_id=f"dev.neasr.UiTest{next(_APP_COUNTER)}",
        flags=ui.Gio.ApplicationFlags.NON_UNIQUE,
    )
    app.register(None)
    yield app
    with contextlib.suppress(Exception):
        app.quit()


@pytest.fixture
def make_window(gtk_app, tmp_path: Path, gtk_display_available):
    settings_path = tmp_path / "ne-asr" / "settings.json"
    windows: list[Any] = []

    def factory(**overrides: Any):
        options: dict[str, Any] = {
            "port": 19999,
            "settings_path": settings_path,
            "ensure_daemon_fn": lambda port, *, client=None: (False, None),
            "injector_factory": FakeInjector,
            "probe_fn": good_probe,
            "privacy_fn": lambda: False,
            "listener_builder": make_listener_builder(),
            "auto_start": False,
            "client_factory": FakeDaemonClient,
            # Keep the floating HUD out of ordinary UI tests so they never
            # flash a real window (or steal focus) on the developer's desktop.
            "hud_enabled": False,
        }
        options.update(overrides)
        window = ui.DictationWindow(gtk_app, **options)
        windows.append(window)
        return window

    yield factory, settings_path

    for window in windows:
        thread = window._worker_thread
        if thread is not None and thread.is_alive():
            window._closing = True
            controller = window._controller
            if controller is not None:
                controller.request_stop("test cleanup")
            thread.join(timeout=3.0)
        with contextlib.suppress(Exception):
            window.destroy()
    # Drain anything posted by the closing workers.
    pump(timeout=0.05)


def start_backend(window) -> None:
    window.start_backend()
    assert pump(
        lambda: window._controller_ready and window._daemon_ready, timeout=4.0
    ), "backend worker did not become ready"


def enable_mic(window) -> None:
    window._on_mic_clicked()
    assert pump(lambda: window._mic_enabled, timeout=3.0), "microphone probe did not finish"


def close_window(window) -> None:
    window.close()
    assert pump(
        lambda: window._worker_thread is None or not window._worker_thread.is_alive(),
        timeout=4.0,
    ), "backend worker did not stop on close"


# ---------------------------------------------------------------------------
# GTK key mapping and capture dialog
# ---------------------------------------------------------------------------


def test_gdk_keyval_mapping_and_escape(gtk_display_available) -> None:
    Gdk = ui.Gdk
    mapping = [
        ("Alt_L", "alt"),
        ("Alt_R", "right_alt"),
        ("ISO_Level3_Shift", "right_alt"),
        ("Control_L", "ctrl"),
        ("Control_R", "right_ctrl"),
        ("Shift_L", "shift"),
        ("Shift_R", "right_shift"),
        ("Super_L", "super"),
        ("Super_R", "right_super"),
        ("Meta_L", "super"),
        ("Meta_R", "right_super"),
        ("space", "space"),
        ("Return", "enter"),
        ("KP_Enter", "enter"),
        ("Tab", "tab"),
        ("BackSpace", "backspace"),
        ("Delete", "delete"),
        ("Insert", "insert"),
        ("Home", "home"),
        ("End", "end"),
        ("Page_Up", "pageup"),
        ("Page_Down", "pagedown"),
        ("Up", "up"),
        ("Down", "down"),
        ("Left", "left"),
        ("Right", "right"),
        ("F1", "f1"),
        ("F12", "f12"),
        ("a", "a"),
        ("A", "a"),
        ("z", "z"),
        ("1", "1"),
        ("0", "0"),
        ("KP_1", "1"),
        ("comma", "comma"),
        ("period", "period"),
        ("slash", "slash"),
        ("semicolon", "semicolon"),
        ("apostrophe", "apostrophe"),
        ("minus", "minus"),
        ("equal", "equal"),
        ("bracketleft", "leftbrace"),
        ("bracketright", "rightbrace"),
        ("backslash", "backslash"),
        ("grave", "grave"),
    ]
    for gdk_name, expected in mapping:
        keyval = Gdk.keyval_from_name(gdk_name)
        assert keyval, f"GDK has no keyval named {gdk_name!r}"
        assert ui.gdk_keyval_to_key_name(keyval) == expected, gdk_name

    for gdk_name in ("Caps_Lock", "Num_Lock", "F13", "Print", "Pause"):
        keyval = Gdk.keyval_from_name(gdk_name)
        if keyval:
            assert ui.gdk_keyval_to_key_name(keyval) is None, gdk_name

    assert ui.is_gdk_escape(Gdk.KEY_Escape) is True
    assert ui.is_gdk_escape(Gdk.keyval_from_name("F9")) is False


def _make_capture_dialog(app, results, validator=None):
    parent = ui.Gtk.Window(application=app)
    dialog = ui._ShortcutCaptureDialog(
        parent=parent,
        action=ACTION_START_LISTENING,
        validator=validator or (lambda _candidate: None),
        on_done=results.append,
    )
    return parent, dialog


def _keyval(name: str) -> int:
    keyval = ui.Gdk.keyval_from_name(name)
    assert keyval, f"no GDK keyval for {name!r}"
    return keyval


def test_capture_dialog_accepts_chord_on_main_key_press(gtk_display_available, gtk_app) -> None:
    results: list[Any] = []
    parent, dialog = _make_capture_dialog(gtk_app, results)
    try:
        for name in ("Control_L", "Alt_L"):
            assert dialog.handle_key_pressed(_keyval(name)) is True
        assert results == []
        assert "Ctrl + Alt" in dialog.preview_label.get_text()
        assert "…" in dialog.preview_label.get_text()

        assert dialog.handle_key_pressed(_keyval("space")) is True
        assert results == [parse_shortcut("ctrl+alt+space")]
        assert dialog._done is True
        # Further events after completion are ignored.
        assert dialog.handle_key_pressed(_keyval("a")) is True
        assert dialog.handle_key_released(_keyval("space")) is True
        assert len(results) == 1
    finally:
        parent.destroy()


def test_capture_dialog_accepts_single_right_modifier_on_release(
    gtk_display_available, gtk_app
) -> None:
    results: list[Any] = []
    parent, dialog = _make_capture_dialog(gtk_app, results)
    try:
        assert dialog.handle_key_pressed(_keyval("Alt_R")) is True
        assert results == []
        assert dialog.preview_label.get_text() == "Right Alt + …"
        assert dialog.handle_key_released(_keyval("Alt_R")) is True
        assert results == [parse_shortcut("right_alt")]
    finally:
        parent.destroy()


def test_capture_dialog_rejects_unsafe_single_keys_then_recovers(
    gtk_display_available, gtk_app
) -> None:
    results: list[Any] = []
    parent, dialog = _make_capture_dialog(gtk_app, results)
    try:
        # A printable key alone is rejected and shows an actionable error.
        assert dialog.handle_key_pressed(_keyval("a")) is True
        assert results == []
        assert "cannot be used alone" in dialog.error_label.get_text()
        assert "ctrl+space" in dialog.error_label.get_text()
        # Auto-repeat of the held rejected key does nothing.
        assert dialog.handle_key_pressed(_keyval("a")) is True
        assert dialog.handle_key_released(_keyval("a")) is True
        assert results == []

        # A left modifier alone is also rejected on release.
        assert dialog.handle_key_pressed(_keyval("Control_L")) is True
        assert results == []
        assert dialog.handle_key_released(_keyval("Control_L")) is True
        assert results == []
        assert "common desktop shortcuts" in dialog.error_label.get_text()
        assert "right_alt" in dialog.error_label.get_text()

        # A proper chord still works afterwards.
        dialog.handle_key_pressed(_keyval("Control_L"))
        dialog.handle_key_pressed(_keyval("a"))
        assert results == [parse_shortcut("ctrl+a")]
    finally:
        parent.destroy()


def test_capture_dialog_validator_rejection_and_retry(
    gtk_display_available, gtk_app
) -> None:
    results: list[Any] = []
    seen: list[str] = []

    def validator(candidate):
        seen.append(candidate.text if candidate is not None else "<clear>")
        if candidate is not None and candidate.text == "ctrl+a":
            return "Ctrl + A is already used by another action."
        return None

    parent, dialog = _make_capture_dialog(gtk_app, results, validator)
    try:
        dialog.handle_key_pressed(_keyval("Control_L"))
        dialog.handle_key_pressed(_keyval("a"))
        assert results == []
        assert dialog._done is False
        assert "already used" in dialog.error_label.get_text()
        assert seen == ["ctrl+a"]

        # Release the rejected chord; the error persists until the next key.
        dialog.handle_key_released(_keyval("a"))
        dialog.handle_key_released(_keyval("Control_L"))
        assert results == []

        # A different chord is offered to the validator and accepted.
        dialog.handle_key_pressed(_keyval("Alt_L"))
        dialog.handle_key_pressed(_keyval("F8"))
        assert seen == ["ctrl+a", "alt+f8"]
        assert results == [parse_shortcut("alt+f8")]
    finally:
        parent.destroy()


def test_capture_dialog_bare_modifiers_clear_escape_and_unsupported(
    gtk_display_available, gtk_app
) -> None:
    results: list[Any] = []
    parent, dialog = _make_capture_dialog(gtk_app, results)
    try:
        # Two modifiers with no main key produce no shortcut and reset cleanly.
        dialog.handle_key_pressed(_keyval("Control_L"))
        dialog.handle_key_pressed(_keyval("Shift_L"))
        dialog.handle_key_released(_keyval("Shift_L"))
        dialog.handle_key_released(_keyval("Control_L"))
        assert results == []
        assert dialog.error_label.get_text() == ""
        assert dialog.preview_label.get_text() == "Press a key combination…"

        # Unsupported keys show an error but do not close the dialog.
        caps = ui.Gdk.keyval_from_name("Caps_Lock")
        if caps:
            assert dialog.handle_key_pressed(caps) is True
            assert "Unsupported key" in dialog.error_label.get_text()
            assert results == []

        # Auto-repeat for modifiers is ignored and the validator runs once.
        validator_calls: list[Any] = []

        parent2, dialog2 = _make_capture_dialog(
            gtk_app,
            results,
            lambda candidate: validator_calls.append(candidate) or None,
        )
        try:
            dialog2.handle_key_pressed(_keyval("Control_L"))
            dialog2.handle_key_pressed(_keyval("Control_L"))
            dialog2.handle_key_pressed(_keyval("F9"))
            assert [c.text for c in validator_calls] == ["ctrl+f9"]
            assert results == [parse_shortcut("ctrl+f9")]
        finally:
            parent2.destroy()
    finally:
        parent.destroy()


def test_capture_dialog_cancel_clear_and_close_request(
    gtk_display_available, gtk_app
) -> None:
    # Escape cancels.
    results: list[Any] = []
    parent, dialog = _make_capture_dialog(gtk_app, results)
    try:
        assert dialog.handle_key_pressed(ui.Gdk.KEY_Escape) is True
        assert results == [ui.CAPTURE_CANCELLED]
        assert dialog._done is True
        dialog.cancel()  # idempotent
        assert len(results) == 1
    finally:
        parent.destroy()

    # The window close button cancels as well.
    results2: list[Any] = []
    parent2, dialog2 = _make_capture_dialog(gtk_app, results2)
    try:
        assert dialog2._on_close_request() is True
        assert results2 == [ui.CAPTURE_CANCELLED]
    finally:
        parent2.destroy()

    # Clear calls the validator with None and returns None (unassigned).
    validated: list[Any] = []
    results3: list[Any] = []
    parent3, dialog3 = _make_capture_dialog(
        gtk_app, results3, lambda candidate: validated.append(candidate) or None
    )
    try:
        dialog3._on_clear_clicked()
        assert validated == [None]
        assert results3 == [None]
    finally:
        parent3.destroy()


# ---------------------------------------------------------------------------
# Settings and initial window state
# ---------------------------------------------------------------------------


def test_window_initial_state_and_defaults(make_window) -> None:
    make, settings_path = make_window
    window = make()

    assert window.get_title() == "ne-asr — Nepali/English Dictation"
    assert window._settings_error is None
    assert window._settings.shortcuts == DEFAULT_SHORTCUT_TEXTS
    assert {a: s.text for a, s in window._shortcuts.items()} == DEFAULT_SHORTCUT_TEXTS
    expected_labels = {
        ACTION_PUSH_TO_TALK: "Right Alt",
        ACTION_TOGGLE_LISTENING: "Ctrl + Alt + Space",
        ACTION_START_LISTENING: "F9",
        ACTION_STOP_LISTENING: "F10",
    }
    for action, label in expected_labels.items():
        assert window.shortcut_labels[action].get_text() == label
        assert window.shortcut_labels[action].get_tooltip_text().endswith(
            DEFAULT_SHORTCUT_TEXTS[action]
        )

    # Controls start disabled until the backend, microphone, and idle state
    # are ready; only the microphone button and settings path are active.
    assert not window.start_button.get_sensitive()
    assert not window.stop_button.get_sensitive()
    assert not window.reset_shortcuts_button.get_sensitive()
    assert not window.retry_shortcuts_button.get_sensitive()
    assert all(
        not button.get_sensitive() for button in window.shortcut_buttons.values()
    )
    assert window.mic_button.get_sensitive()
    assert not window.copy_button.get_sensitive()
    assert not window.clear_button.get_sensitive()
    assert window.status_pill.get_text() == "Idle"
    assert "Not checked" in window.mic_status_label.get_text()
    assert "Shortcuts start when the daemon is ready." == (
        window.shortcuts_status_label.get_text()
    )
    assert str(settings_path) in window.config_label.get_text()
    activity = text_of(window.activity_view)
    assert f"Settings loaded from {settings_path}" in activity
    assert "Enable Microphone Access" in activity
    assert window._shortcuts[ACTION_PUSH_TO_TALK] == parse_shortcut("right_alt")


def test_window_loads_custom_settings_and_unassigned(make_window) -> None:
    make, settings_path = make_window
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps(
            {
                "version": 1,
                "shortcuts": {
                    "start_listening": "F8",
                    "stop_listening": "",
                },
            }
        ),
        encoding="utf-8",
    )
    window = make()
    assert window._settings_error is None
    assert window._shortcuts[ACTION_START_LISTENING] == parse_shortcut("f8")
    assert window._shortcuts[ACTION_STOP_LISTENING] is None
    assert window._shortcuts[ACTION_PUSH_TO_TALK] == parse_shortcut("right_alt")
    assert window.shortcut_labels[ACTION_START_LISTENING].get_text() == "F8"
    assert window.shortcut_labels[ACTION_STOP_LISTENING].get_text() == "Unassigned"
    assert window.shortcut_labels[ACTION_TOGGLE_LISTENING].get_text() == (
        "Ctrl + Alt + Space"
    )


def test_window_bad_settings_falls_back_to_defaults_with_warning(make_window) -> None:
    make, settings_path = make_window
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps({"shortcuts": {"quit": "f9"}}), encoding="utf-8"
    )
    window = make()
    assert window._settings_error is not None
    assert "unknown shortcut action" in window._settings_error
    assert window._settings.shortcuts == DEFAULT_SHORTCUT_TEXTS
    assert window._shortcuts[ACTION_START_LISTENING] == parse_shortcut("f9")
    assert "Shortcut warning" in window.shortcuts_status_label.get_text()
    assert "Settings warning" in text_of(window.activity_view)


def test_window_env_override_and_invalid_env_override(
    make_window, monkeypatch: pytest.MonkeyPatch
) -> None:
    make, _settings_path = make_window
    monkeypatch.setenv("NE_ASR_HOTKEY", "ctrl+shift+space")
    window = make()
    assert window._settings_error is None
    assert window._shortcuts[ACTION_PUSH_TO_TALK] == parse_shortcut(
        "ctrl+shift+space"
    )
    assert window.shortcut_labels[ACTION_PUSH_TO_TALK].get_text() == (
        "Ctrl + Shift + Space"
    )
    # The settings file was not rewritten by the environment override.
    assert not _settings_path.exists()

    monkeypatch.setenv("NE_ASR_HOTKEY", "not_a_key")
    window2 = make()
    assert window2._settings_error is not None
    assert "NE_ASR_HOTKEY" in window2._settings_error
    # Falls back to the saved defaults instead of the invalid override.
    assert window2._shortcuts[ACTION_PUSH_TO_TALK] == parse_shortcut("right_alt")
    assert window2.shortcut_labels[ACTION_PUSH_TO_TALK].get_text() == "Right Alt"
    assert "Shortcut warning" in window2.shortcuts_status_label.get_text()


# ---------------------------------------------------------------------------
# Microphone access, listening, transcript, shortcuts (full worker flow)
# ---------------------------------------------------------------------------


def test_mic_listen_stop_transcript_and_shortcuts_flow(make_window) -> None:
    make, _settings_path = make_window
    builder = make_listener_builder()
    injector = FakeInjector()
    clients: list[FakeDaemonClient] = []
    ensured: list[int] = []
    probes: list[int] = []
    process = FakeProcess()

    def ensure(port, *, client=None):
        ensured.append(port)
        return True, process

    def client_factory(port):
        client = FakeDaemonClient(port)
        clients.append(client)
        return client

    def probe():
        probes.append(1)
        return good_probe()

    window = make(
        ensure_daemon_fn=ensure,
        injector_factory=lambda: injector,
        probe_fn=probe,
        privacy_fn=lambda: False,
        listener_builder=builder,
        client_factory=client_factory,
    )
    window.present()
    start_backend(window)

    assert ensured == [19999]
    assert len(clients) == 1
    client = clients[0]
    assert "auto-started" in window.daemon_status_label.get_text()
    assert "Started asr-daemon on 127.0.0.1:19999" in text_of(window.activity_view)
    assert len(builder.instances) == 1
    listener = builder.instances[0]
    assert listener.started
    assert {a: s.text for a, s in listener.shortcuts.items()} == DEFAULT_SHORTCUT_TEXTS
    assert "Global shortcuts active" in window.shortcuts_status_label.get_text()
    assert window.start_button.get_sensitive() is False

    # Enable Microphone Access: probes in a worker thread and enables Start.
    enable_mic(window)
    assert probes == [1]
    assert "Device: Test Mic (index 4)" == window.mic_device_label.get_text()
    assert "Microphone access enabled" in window.mic_status_label.get_text()
    assert "level 0.0500" in window.mic_status_label.get_text()
    assert window.start_button.get_sensitive() is True
    assert window.stop_button.get_sensitive() is False

    # Start Listening button.
    window._on_start_clicked()
    assert pump(lambda: window._state == STATE_RECORDING)
    assert client.commands == [protocol.CMD_RECORD_START]
    assert window.status_pill.get_text() == "Recording"
    assert "listening" in window.status_detail_label.get_text()
    assert window.start_button.get_sensitive() is False
    assert window.stop_button.get_sensitive() is True

    # Stop Listening button previews the transcript and does NOT inject.
    window._on_stop_clicked()
    assert pump(
        lambda: window._state == STATE_IDLE
        and window._last_transcript == "नमस्ते hello"
    )
    assert client.commands == [protocol.CMD_RECORD_START, protocol.CMD_RECORD_STOP]
    assert injector.injected == []
    assert text_of(window.transcript_view) == "नमस्ते hello"
    assert "Language: mixed" in window.transcript_meta_label.get_text()
    assert "1.23 s" in window.transcript_meta_label.get_text()
    assert window.copy_button.get_sensitive() is True
    assert window.clear_button.get_sensitive() is True
    assert "Transcript shown in the UI; not inserted" in text_of(window.activity_view)
    assert window.status_pill.get_text() == "Idle"
    assert window.start_button.get_sensitive() is True
    assert window.stop_button.get_sensitive() is False

    # Global shortcuts start/stop and inject into the focused window.
    listener.on_action_down(ACTION_START_LISTENING)
    assert pump(lambda: window._state == STATE_RECORDING)
    listener.on_action_down(ACTION_STOP_LISTENING)
    assert pump(
        lambda: window._state == STATE_IDLE and injector.injected == ["नमस्ते hello"]
    )
    assert client.commands == [
        protocol.CMD_RECORD_START,
        protocol.CMD_RECORD_STOP,
        protocol.CMD_RECORD_START,
        protocol.CMD_RECORD_STOP,
    ]

    # Push-to-talk hold/release through the action listener.
    listener.on_action_down(ACTION_PUSH_TO_TALK)
    assert pump(lambda: window._state == STATE_RECORDING)
    listener.on_action_up(ACTION_PUSH_TO_TALK)
    assert pump(
        lambda: window._state == STATE_IDLE
        and len(injector.injected) == 2
    )
    assert injector.injected == ["नमस्ते hello", "नमस्ते hello"]

    # Copy + clear transcript controls.
    window._on_copy_clicked()
    assert window.copy_button.get_label() == "Copied"
    assert "Transcript copied to clipboard." in text_of(window.activity_view)
    window._on_clear_transcript_clicked()
    assert text_of(window.transcript_view) == ""
    assert window._last_transcript == ""
    assert window.transcript_meta_label.get_text() == "No transcript yet"
    assert window.copy_button.get_sensitive() is False
    assert window.clear_button.get_sensitive() is False

    # Closing stops the worker, listener, and owned daemon.
    close_window(window)
    assert listener.stop_calls >= 1
    assert client.shutdown_calls == [2.0]
    assert process.wait_calls == [5.0]


def test_reused_daemon_is_not_shut_down_and_controls_follow_state(make_window) -> None:
    make, _settings_path = make_window
    builder = make_listener_builder()
    client_holder: list[FakeDaemonClient] = []

    def client_factory(port):
        client = FakeDaemonClient(port)
        client_holder.append(client)
        return client

    window = make(
        ensure_daemon_fn=lambda port, *, client=None: (False, None),
        injector_factory=FakeInjector,
        listener_builder=builder,
        client_factory=client_factory,
    )
    window.present()
    start_backend(window)
    client = client_holder[0]
    assert "using already-running daemon" in window.daemon_status_label.get_text()
    assert "Using already-running asr-daemon on 127.0.0.1:19999" in text_of(
        window.activity_view
    )

    # Without a verified microphone, Start stays disabled even with a listener.
    assert window.start_button.get_sensitive() is False
    enable_mic(window)
    assert window.start_button.get_sensitive() is True

    # While recording, shortcut editing and mic re-probing are disabled.
    window._on_start_clicked()
    assert pump(lambda: window._state == STATE_RECORDING)
    assert all(
        not button.get_sensitive() for button in window.shortcut_buttons.values()
    )
    assert not window.reset_shortcuts_button.get_sensitive()
    assert not window.mic_button.get_sensitive()
    window._on_stop_clicked()
    assert pump(lambda: window._state == STATE_IDLE)
    assert all(
        button.get_sensitive() for button in window.shortcut_buttons.values()
    )
    assert window.mic_button.get_sensitive()

    # The pre-existing daemon is left running on close.
    close_window(window)
    assert client.shutdown_calls == []
    assert [listener.stop_calls for listener in builder.instances] == [1]


def test_microphone_privacy_failure_and_open_settings(make_window, monkeypatch) -> None:
    make, _settings_path = make_window
    builder = make_listener_builder()
    probe_calls: list[int] = []
    window = make(
        probe_fn=lambda: probe_calls.append(1) or good_probe(),
        privacy_fn=lambda: True,
        listener_builder=builder,
    )
    window.present()
    start_backend(window)
    assert window.start_button.get_sensitive() is False

    # Privacy switch disabled: no probe is attempted, Start stays disabled.
    enable_mic_attempt = window._on_mic_clicked()
    assert enable_mic_attempt is None
    assert pump(lambda: "failed" in window.mic_status_label.get_text(), timeout=2.0)
    assert probe_calls == []
    message = window.mic_status_label.get_text()
    assert "Microphone access failed" in message
    assert "Privacy & Security → Microphone" in message
    assert "Open Privacy Settings" in message
    assert window._mic_enabled is False
    assert window.start_button.get_sensitive() is False
    assert "error-text" in window.mic_status_label.get_css_classes()

    # Opening privacy settings tries gnome-control-center first.
    popen_calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_popen(command, **kwargs):
        popen_calls.append((list(command), kwargs))
        return object()

    monkeypatch.setattr(
        ui.shutil,
        "which",
        lambda name: "/usr/bin/gnome-control-center"
        if name == "gnome-control-center"
        else None,
    )
    monkeypatch.setattr(ui.subprocess, "Popen", fake_popen)
    window._on_open_privacy_settings()
    assert popen_calls == [
        (
            ["gnome-control-center", "privacy"],
            {
                "stdout": ui.subprocess.DEVNULL,
                "stderr": ui.subprocess.DEVNULL,
                "start_new_session": True,
            },
        )
    ]
    assert "Opened microphone privacy settings" in text_of(window.activity_view)

    # Falls back to xdg-open, then to a manual instruction.
    popen_calls.clear()
    monkeypatch.setattr(
        ui.shutil,
        "which",
        lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None,
    )
    window._on_open_privacy_settings()
    assert popen_calls[0][0] == ["xdg-open", "settings://privacy"]

    popen_calls.clear()
    monkeypatch.setattr(ui.shutil, "which", lambda _name: None)
    window._on_open_privacy_settings()
    assert popen_calls == []
    assert "Could not open settings automatically" in text_of(window.activity_view)


def test_microphone_probe_exception_and_failed_result(make_window) -> None:
    make, _settings_path = make_window
    window = make(
        probe_fn=lambda: (_ for _ in ()).throw(RuntimeError("PortAudio boom")),
        privacy_fn=lambda: None,
    )
    window.present()
    window._on_mic_clicked()
    assert pump(lambda: "failed" in window.mic_status_label.get_text(), timeout=2.0)
    assert "PortAudio boom" in window.mic_status_label.get_text()
    assert window._mic_enabled is False
    assert window.start_button.get_sensitive() is False

    window2 = make(
        probe_fn=lambda: MicrophoneProbe(
            ok=False,
            device_name="Broken Mic",
            error="Could not access the microphone: device busy.",
        ),
        privacy_fn=lambda: False,
    )
    window2.present()
    window2._on_mic_clicked()
    assert pump(lambda: "failed" in window2.mic_status_label.get_text(), timeout=2.0)
    assert "device busy" in window2.mic_status_label.get_text()
    assert window2._mic_enabled is False


def test_microphone_failure_resets_probing_flag(make_window) -> None:
    make, _settings_path = make_window
    # A privacy check that raises is treated as "unknown" and still probes.
    window = make(privacy_fn=lambda: (_ for _ in ()).throw(RuntimeError("gsettings")))
    window.present()
    enable_mic(window)
    assert window._mic_enabled is True
    assert window._mic_probing is False


def test_low_microphone_level_shows_hint(make_window) -> None:
    make, _settings_path = make_window
    low = MicrophoneProbe(
        ok=True, device_name="Quiet Mic", sample_rate=16000, frames=5600, rms=0.0005
    )
    window = make(probe_fn=lambda: low, privacy_fn=lambda: False)
    window.present()
    enable_mic(window)
    message = window.mic_status_label.get_text()
    assert "very low" in message
    assert "Device: Quiet Mic" == window.mic_device_label.get_text()


# ---------------------------------------------------------------------------
# Shortcut editing from the UI
# ---------------------------------------------------------------------------


def test_capture_changes_and_saves_shortcuts_live(make_window) -> None:
    make, settings_path = make_window
    builder = make_listener_builder()
    window = make(listener_builder=builder)
    window.present()
    start_backend(window)
    first_listener = builder.instances[0]
    assert first_listener.stop_calls == 0

    window._begin_capture(ACTION_START_LISTENING)
    dialog = window._capture_dialog
    assert dialog is not None
    assert first_listener.stop_calls == 1
    assert not window.start_button.get_sensitive()
    assert not window.reset_shortcuts_button.get_sensitive()
    assert not window.retry_shortcuts_button.get_sensitive()
    assert not all(
        button.get_sensitive() for button in window.shortcut_buttons.values()
    )
    assert "paused" in window.shortcuts_status_label.get_text()
    # A second capture request is ignored while one is open.
    window._begin_capture(ACTION_STOP_LISTENING)
    assert window._capture_dialog is dialog

    dialog.handle_key_pressed(_keyval("F8"))
    assert window._capture_dialog is None
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved == {
        "version": 1,
        "shortcuts": {
            "push_to_talk": "right_alt",
            "toggle_listening": "ctrl+alt+space",
            "start_listening": "f8",
            "stop_listening": "f10",
        },
    }
    assert window._shortcuts[ACTION_START_LISTENING] == parse_shortcut("f8")
    assert window.shortcut_labels[ACTION_START_LISTENING].get_text() == "F8"
    assert "Start listening shortcut set to F8." in text_of(window.activity_view)
    assert len(builder.instances) == 2
    assert builder.instances[1].started
    # Suspending the listener already stopped it and cleared the reference, so
    # the replacement does not stop it a second time.
    assert first_listener.stop_calls == 1
    assert builder.instances[1].shortcuts[ACTION_START_LISTENING] == parse_shortcut("f8")
    # Start still waits for microphone access; shortcut editing is re-enabled.
    assert window.start_button.get_sensitive() is False
    assert all(button.get_sensitive() for button in window.shortcut_buttons.values())
    assert window.reset_shortcuts_button.get_sensitive() is True
    assert window.retry_shortcuts_button.get_sensitive() is True
    assert "Global shortcuts active" in window.shortcuts_status_label.get_text()

    # Conflict: assigning F8 (already Start listening) to Stop listening is
    # rejected inside the dialog; the file and listener stay unchanged.
    window._begin_capture(ACTION_STOP_LISTENING)
    dialog = window._capture_dialog
    assert dialog is not None
    dialog.handle_key_pressed(_keyval("F8"))
    assert window._capture_dialog is dialog
    assert "assigned to both" in dialog.error_label.get_text()
    assert json.loads(settings_path.read_text(encoding="utf-8")) == saved
    assert len(builder.instances) == 2
    dialog.handle_key_released(_keyval("F8"))
    # Escape cancels and resumes listening with the same shortcuts.
    dialog.handle_key_pressed(ui.Gdk.KEY_Escape)
    assert window._capture_dialog is None
    assert "cancelled" in text_of(window.activity_view)
    assert len(builder.instances) == 3  # resumed via restart_listener(None)
    assert builder.instances[2].started
    assert builder.instances[1].stop_calls >= 1
    assert window._shortcuts[ACTION_STOP_LISTENING] == parse_shortcut("f10")

    # Clear (unassign) an action from the capture dialog.
    window._begin_capture(ACTION_TOGGLE_LISTENING)
    dialog = window._capture_dialog
    assert dialog is not None
    dialog._on_clear_clicked()
    assert window._capture_dialog is None
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["shortcuts"]["toggle_listening"] == ""
    assert window._shortcuts[ACTION_TOGGLE_LISTENING] is None
    assert window.shortcut_labels[ACTION_TOGGLE_LISTENING].get_text() == "Unassigned"
    assert "Unassigned." in text_of(window.activity_view)
    assert builder.instances[-1].shortcuts[ACTION_TOGGLE_LISTENING] is None

    # Reset to defaults writes defaults and applies them live.
    window._on_reset_shortcuts_clicked()
    assert json.loads(settings_path.read_text(encoding="utf-8")) == {
        "version": 1,
        "shortcuts": DEFAULT_SHORTCUT_TEXTS,
    }
    assert window._shortcuts[ACTION_TOGGLE_LISTENING] == parse_shortcut(
        "ctrl+alt+space"
    )
    assert window.shortcut_labels[ACTION_START_LISTENING].get_text() == "F9"
    assert window.shortcut_labels[ACTION_TOGGLE_LISTENING].get_text() == (
        "Ctrl + Alt + Space"
    )
    assert "Shortcuts reset to defaults." in text_of(window.activity_view)
    assert builder.instances[-1].shortcuts[ACTION_START_LISTENING] == parse_shortcut("f9")

    close_window(window)


def test_shortcut_save_failure_reports_and_restores_listener(
    make_window, monkeypatch: pytest.MonkeyPatch
) -> None:
    make, settings_path = make_window
    builder = make_listener_builder()
    window = make(listener_builder=builder)
    window.present()
    start_backend(window)

    def failing_save(_settings, *, path=None, env=None):
        raise ui.SettingsError("disk full")

    monkeypatch.setattr(ui, "save_settings", failing_save)
    window._begin_capture(ACTION_START_LISTENING)
    dialog = window._capture_dialog
    assert dialog is not None
    dialog.handle_key_pressed(_keyval("F8"))
    assert window._capture_dialog is None
    assert "Could not save shortcut: disk full" in (
        window.shortcuts_status_label.get_text()
    )
    assert "Shortcut not changed: disk full" in text_of(window.activity_view)
    assert not settings_path.exists()
    # Old shortcuts restored via restart_listener(None) after the save error.
    assert len(builder.instances) == 2
    assert builder.instances[-1].shortcuts[ACTION_START_LISTENING] == parse_shortcut("f9")
    assert window.shortcut_labels[ACTION_START_LISTENING].get_text() == "F9"
    assert window._controller.listener_error is None
    assert window._controller.listener_fallback_active is False
    # The save error stays visible (not hidden by the resume status refresh).
    assert window.shortcuts_status_label.get_text() == (
        "Could not save shortcut: disk full"
    )
    assert "error-text" in window.shortcuts_status_label.get_css_classes()

    close_window(window)


def test_shortcut_listener_failure_shows_fallback_and_retry(
    make_window, monkeypatch: pytest.MonkeyPatch
) -> None:
    make, _settings_path = make_window
    fail_flag = {"fail": True}
    builder = make_listener_builder(
        fail_when=lambda snapshot, _call: (
            fail_flag["fail"]
            and snapshot[ACTION_START_LISTENING] is not None
            and snapshot[ACTION_START_LISTENING].text == "f8"
        )
    )
    window = make(listener_builder=builder)
    window.present()
    start_backend(window)
    assert len(builder.instances) == 1
    assert builder.instances[0].shortcuts[ACTION_START_LISTENING] == parse_shortcut("f9")

    # The new shortcuts fail to start; the previous listener is restored.
    window._begin_capture(ACTION_START_LISTENING)
    window._capture_dialog.handle_key_pressed(_keyval("F8"))
    assert window.shortcut_labels[ACTION_START_LISTENING].get_text() == "F8"
    status = window.shortcuts_status_label.get_text()
    assert "New shortcuts could not be applied" in status
    assert "previous shortcuts are still active" in status
    assert "simulated shortcut listener failure" in status
    assert "error-text" in window.shortcuts_status_label.get_css_classes()
    assert "New shortcuts could not be applied" in text_of(window.activity_view)
    # The restored fallback listener runs the old shortcuts.
    assert len(builder.instances) == 2
    assert builder.instances[1].shortcuts[ACTION_START_LISTENING] == parse_shortcut("f9")
    assert builder.instances[0].stop_calls >= 1
    assert builder.instances[1].started

    # Retry still fails: fallback restored again, retry remains enabled.
    window._on_retry_shortcuts_clicked()
    assert "New shortcuts could not be applied" in (
        window.shortcuts_status_label.get_text()
    )
    assert len(builder.instances) == 3
    assert builder.instances[2].shortcuts[ACTION_START_LISTENING] == parse_shortcut("f9")
    assert builder.instances[1].stop_calls >= 1

    # Flip the failure off and retry: new shortcuts activate cleanly.
    fail_flag["fail"] = False
    window._on_retry_shortcuts_clicked()
    assert window._controller.listener_fallback_active is False
    assert window._controller.listener_error is None
    status = window.shortcuts_status_label.get_text()
    assert "Global shortcuts active" in status
    assert "ok-text" in window.shortcuts_status_label.get_css_classes()
    assert len(builder.instances) == 4
    assert builder.instances[-1].shortcuts[ACTION_START_LISTENING] == parse_shortcut("f8")
    assert builder.instances[-1].started
    assert builder.instances[2].stop_calls >= 1

    close_window(window)


def test_owned_daemon_shutdown_after_injector_unavailable(make_window) -> None:
    make, _settings_path = make_window
    builder = make_listener_builder()
    process = FakeProcess()
    clients: list[FakeDaemonClient] = []

    def client_factory(port):
        client = FakeDaemonClient(port)
        clients.append(client)
        return client

    window = make(
        ensure_daemon_fn=lambda port, *, client=None: (True, process),
        injector_factory=lambda: (_ for _ in ()).throw(RuntimeError("no injector")),
        listener_builder=builder,
        client_factory=client_factory,
    )
    window.present()
    start_backend(window)
    assert "Injection backend unavailable: no injector" in text_of(
        window.activity_view
    )
    assert isinstance(window._controller._injector, ui._UnavailableInjector)

    # Preview Stop still works without an injection backend.
    enable_mic(window)
    window._on_start_clicked()
    assert pump(lambda: window._state == STATE_RECORDING)
    window._on_stop_clicked()
    assert pump(lambda: window._state == STATE_IDLE and window._last_transcript)
    assert window.status_pill.get_text() == "Idle"
    assert text_of(window.transcript_view) == "नमस्ते hello"

    close_window(window)
    assert clients[0].shutdown_calls == [2.0]
    assert process.wait_calls == [5.0]


def test_injector_unavailable_via_is_available(make_window) -> None:
    make, _settings_path = make_window
    injector = FakeInjector(available=(False, "wl-copy not installed"))
    window = make(injector_factory=lambda: injector)
    window.present()
    start_backend(window)
    assert "Injection backend unavailable: wl-copy not installed" in text_of(
        window.activity_view
    )
    assert isinstance(window._controller._injector, ui._UnavailableInjector)
    close_window(window)


# ---------------------------------------------------------------------------
# Daemon failure and CLI
# ---------------------------------------------------------------------------


def test_daemon_start_failure_disables_controls_and_shows_error(make_window) -> None:
    make, _settings_path = make_window

    def failing_ensure(port, *, client=None):
        raise DaemonClientError(
            "Could not launch asr-daemon: missing model. Start manually with: scripts/run_daemon.sh"
        )

    window = make(ensure_daemon_fn=failing_ensure)
    window.present()
    assert not window.start_button.get_sensitive()
    window.start_backend()
    assert pump(lambda: "failed:" in window.daemon_status_label.get_text())
    assert "missing model" in window.daemon_status_label.get_text()
    assert "ASR daemon failed: Could not launch asr-daemon" in text_of(
        window.activity_view
    )
    assert window._daemon_ready is False
    assert window._controller_ready is False
    assert window._controller is None
    assert window.status_pill.get_text() == "Error"
    assert "status-error" in window.status_pill.get_css_classes()
    assert not window.start_button.get_sensitive()
    assert not window.stop_button.get_sensitive()
    assert not window.mic_button.get_sensitive()
    assert all(
        not button.get_sensitive() for button in window.shortcut_buttons.values()
    )
    assert not window.retry_shortcuts_button.get_sensitive()
    close_window(window)


def test_window_survives_unexpected_worker_exception(make_window) -> None:
    make, _settings_path = make_window

    def ensure_then_crash(port, *, client=None):
        return False, None

    class ExplodingInjector:
        def is_available(self):
            return True, ""

        def inject(self, _text):
            return True

    def exploding_listener_builder(*_args, **_kwargs):
        raise RuntimeError("unexpected builder bug")

    window = make(
        ensure_daemon_fn=ensure_then_crash,
        injector_factory=ExplodingInjector,
        listener_builder=exploding_listener_builder,
    )
    window.present()
    window.start_backend()
    assert pump(lambda: "failed:" in window.daemon_status_label.get_text())
    assert "unexpected builder bug" in window.daemon_status_label.get_text()
    assert window._controller_ready is False
    assert window.status_pill.get_text() == "Error"
    assert not window.start_button.get_sensitive()
    close_window(window)


def test_ui_main_port_validation_and_gtk_error(monkeypatch, capsys) -> None:
    monkeypatch.setattr(ui, "GTK_IMPORT_ERROR", None)
    assert ui.main(["--port", "0"]) == 2
    captured = capsys.readouterr()
    assert "port must be between 1 and 65535" in captured.err

    assert ui.main(["--port", "70000"]) == 2
    assert "port must be between 1 and 65535" in capsys.readouterr().err

    # With an unknown env port the message comes from config validation.
    monkeypatch.setenv("NE_ASR_PORT", "not-a-port")
    assert ui.main([]) == 2
    assert "NE_ASR_PORT" in capsys.readouterr().err

    monkeypatch.setattr(ui, "GTK_IMPORT_ERROR", RuntimeError("No module named gi"))
    assert ui.main(["--port", "8765"]) == 2
    err = capsys.readouterr().err
    assert "needs GTK4 Python bindings" in err
    assert "python3-gi gir1.2-gtk-4.0" in err
    assert "scripts/run_ui.sh" in err


# ---------------------------------------------------------------------------
# Realtime (partial) transcript and floating listening HUD
# ---------------------------------------------------------------------------


class FakeHUD:
    """Stand-in for :class:`ne_asr.hud.ListeningHUD` (no real window)."""

    def __init__(self) -> None:
        self.visible = False
        self.show_count = 0
        self.hide_count = 0
        self.statuses: list[str] = []
        self.partials: list[str] = []
        self.destroyed = False

    def show(self, *, status: str = "Listening…") -> None:
        self.visible = True
        self.show_count += 1
        self.statuses.append(status)

    def hide(self) -> None:
        self.visible = False
        self.hide_count += 1

    def set_status(self, text: str) -> None:
        self.statuses.append(text)

    def set_partial(self, text: str) -> None:
        self.partials.append(text)

    def destroy(self) -> None:
        self.destroyed = True
        self.visible = False


def test_partial_transcript_updates_live_label_and_resets(make_window) -> None:
    make, _settings_path = make_window
    window = make()
    window.present()
    start_backend(window)
    enable_mic(window)

    # Idle placeholder before any recording.
    assert "Live transcript appears here" in window.partial_label.get_text()
    assert "partial-empty" in window.partial_label.get_css_classes()

    window._on_start_clicked()
    assert pump(lambda: window._state == STATE_RECORDING)
    # While recording, the placeholder invites the first live words.
    assert "Listening" in window.partial_label.get_text()

    window._apply_partial("नमस्ते लाइभ पाठ", "ne", 1500)
    assert window.partial_label.get_text() == "नमस्ते लाइभ पाठ"
    assert "partial-live" in window.partial_label.get_css_classes()
    assert "partial-empty" not in window.partial_label.get_css_classes()
    assert window._last_partial == "नमस्ते लाइभ पाठ"

    window._on_stop_clicked()
    assert pump(
        lambda: window._state == STATE_IDLE and window._last_transcript
    )
    assert text_of(window.transcript_view) == "नमस्ते hello"
    # The final transcript replaces the live line and clears its state.
    assert "Live transcript appears here" in window.partial_label.get_text()
    assert window._last_partial == ""

    close_window(window)


def test_hud_shows_while_recording_and_hides_on_stop(make_window) -> None:
    make, _settings_path = make_window
    window = make()
    window.present()
    start_backend(window)
    enable_mic(window)
    fake_hud = FakeHUD()
    window._hud = fake_hud

    window._on_start_clicked()
    assert pump(lambda: window._state == STATE_RECORDING)
    assert fake_hud.visible
    assert fake_hud.show_count == 1

    window._apply_partial("लाइभ पाठ", "ne", 900)
    assert fake_hud.partials == ["लाइभ पाठ"]

    window._on_stop_clicked()
    assert pump(
        lambda: window._state == STATE_IDLE and window._last_transcript
    )
    # The HUD is hidden the moment recording ends, returning focus to the
    # target app long before the transcript is pasted into it.
    assert not fake_hud.visible
    assert fake_hud.hide_count >= 1

    close_window(window)
    assert fake_hud.destroyed


def test_window_creates_hud_object_when_enabled(make_window) -> None:
    make, _settings_path = make_window
    window = make(hud_enabled=True)
    assert window._hud is not None
    assert window._hud.available
    window.present()
    close_window(window)
    # Closing the panel destroys the overlay (window itself is lazy).
    assert window._hud is None or not window._hud.available


def test_real_hud_maps_updates_and_hides(gtk_display_available) -> None:
    hud = ui.ListeningHUD()
    assert hud.available
    assert not hud.visible
    hud.show()
    assert hud.visible
    hud.set_partial("नमस्ते जीवित")
    assert hud._partial_label is not None
    assert hud._partial_label.get_text() == "नमस्ते जीवित"
    hud.set_partial("   ")
    assert "live text appears here" in hud._partial_label.get_text()
    hud.hide()
    assert not hud.visible
    # Re-showing after hide reuses the same window.
    hud.show()
    assert hud.visible
    hud.destroy()
    assert not hud.available
    assert not hud.visible
