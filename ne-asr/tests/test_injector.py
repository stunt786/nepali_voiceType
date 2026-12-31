"""Tests for the injector process: state machine, daemon client, autostart."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from ne_asr import protocol
from ne_asr.daemon import ASRDaemon
from ne_asr.hotkey import HotkeyError
from ne_asr.injector import (
    RECORDING_SOURCE_MANUAL,
    RECORDING_SOURCE_PUSH_TO_TALK,
    STATE_ERROR,
    STATE_IDLE,
    STATE_RECORDING,
    STATE_TRANSCRIBING,
    DaemonClient,
    DaemonClientError,
    InjectorController,
    _stop_owned_daemon,
    ensure_daemon,
)


# ---------------------------------------------------------------------------
# Controller fakes
# ---------------------------------------------------------------------------


class FakeClient:
    def __init__(
        self,
        *,
        record_error: Exception | None = None,
        stop_error: Exception | None = None,
        transcript: str = "नमस्ते hello",
        language: str = "mixed",
        on_stop: Any | None = None,
    ) -> None:
        self.calls: list[tuple[dict[str, Any], float]] = []
        self.requests: list[dict[str, Any]] = []
        self.record_error = record_error
        self.stop_error = stop_error
        self.transcript = transcript
        self.language = language
        self.on_stop = on_stop

    def request_ok(self, message, *, timeout=10.0, cancel_event=None):
        self.calls.append((dict(message), timeout))
        cmd = message["cmd"]
        if cmd == protocol.CMD_RECORD_START:
            if self.record_error is not None:
                raise self.record_error
            return {"ok": True}
        if cmd == protocol.CMD_RECORD_STOP:
            if self.on_stop is not None:
                self.on_stop()
            if self.stop_error is not None:
                raise self.stop_error
            return {
                "ok": True,
                "text": self.transcript,
                "language": self.language,
                "duration_ms": 1000,
            }
        raise AssertionError(f"unexpected command {cmd}")

    def request(self, message, *, timeout=10.0, cancel_event=None):
        """Non-blocking request used by the live-partial poller."""
        self.requests.append(dict(message))
        return {"ok": True, "partial": False}


class FakeInjector:
    name = "fake"

    def __init__(self, result: bool | Exception = True) -> None:
        self.result = result
        self.injected: list[str] = []

    def inject(self, text: str) -> bool:
        self.injected.append(text)
        if isinstance(self.result, Exception):
            raise self.result
        return bool(self.result)


class FakeListener:
    def __init__(self, on_press, on_release) -> None:
        self.on_press = on_press
        self.on_release = on_release
        self.started = False
        self.stopped = 0

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped += 1


class FakeTray:
    def __init__(self) -> None:
        self.states: list[tuple[str, str]] = []
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def set_state(self, state: str, message: str = "") -> None:
        self.states.append((state, message))

    def stop(self) -> None:
        self.stopped = True


class ListenerThatFails:
    def __init__(self, on_press, on_release) -> None:
        pass

    def start(self) -> None:
        raise HotkeyError("Permission denied reading keyboard device(s): /dev/input/event3")

    def stop(self) -> None:
        pass


def make_controller(
    *,
    client: FakeClient | None = None,
    injector: FakeInjector | None = None,
    tray: FakeTray | None = None,
    listener_factory=None,
    action_listener_factory=None,
    clock=None,
    on_state=None,
    on_transcript=None,
    on_partial=None,
):
    lines: list[str] = []
    fake_client = client or FakeClient()
    fake_injector = injector or FakeInjector()
    controller = InjectorController(
        client=fake_client,  # type: ignore[arg-type]
        injector=fake_injector,  # type: ignore[arg-type]
        listener_factory=listener_factory,
        action_listener_factory=action_listener_factory,
        tray=tray,
        out=lines.append,
        clock=clock or time.monotonic,
        on_state=on_state,
        on_transcript=on_transcript,
        on_partial=on_partial,
    )
    return controller, fake_client, fake_injector, lines


def drain(controller: InjectorController) -> None:
    """Process currently queued hotkey events without entering run()."""
    while True:
        try:
            event = controller._events.get_nowait()
        except Exception:
            return
        if event != "stop":
            controller._handle_event(event)


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def test_press_release_flow_injects_and_prints_states() -> None:
    tray = FakeTray()
    listener_holder: list[FakeListener] = []

    def factory(on_press, on_release):
        listener = FakeListener(on_press, on_release)
        listener_holder.append(listener)
        return listener

    controller, client, injector, lines = make_controller(
        tray=tray, listener_factory=factory
    )
    controller.start()
    assert listener_holder[0].started
    assert tray.started
    assert controller.state == STATE_IDLE
    assert tray.states[0][0] == STATE_IDLE

    # Queue a press and release before the loop drains them (fast key tap).
    controller.on_press()
    controller.on_release()
    drain(controller)

    assert [call[0]["cmd"] for call in client.calls] == [
        "record_start",
        "record_stop",
    ]
    assert client.calls[1][1] == 180.0  # record_stop timeout
    assert injector.injected == ["नमस्ते hello"]
    assert controller.state == STATE_IDLE
    state_lines = [line for line in lines if line.startswith("[state]")]
    assert state_lines == [
        "[state] idle: ready",
        "[state] recording: listening; release the hotkey to stop",
        "[state] transcribing: waiting for transcript",
        "[state] idle: inserted 12 characters",
    ]
    assert any("Transcript [mixed]: नमस्ते hello" in line for line in lines)
    assert [state for state, _msg in tray.states] == [
        "idle",
        "recording",
        "transcribing",
        "idle",
    ]

    controller.stop()
    assert listener_holder[0].stopped == 1
    assert tray.stopped


def test_second_press_while_recording_is_ignored() -> None:
    controller, client, injector, _lines = make_controller()
    controller.on_press()
    drain(controller)
    assert controller.state == STATE_RECORDING

    controller.on_press()  # auto-repeat / second press while recording
    drain(controller)
    assert [call[0]["cmd"] for call in client.calls] == ["record_start"]

    controller.on_release()
    drain(controller)
    assert injector.injected == ["नमस्ते hello"]


def test_release_without_press_is_ignored() -> None:
    controller, client, injector, _lines = make_controller()
    controller.on_release()
    drain(controller)
    assert client.calls == []
    assert injector.injected == []
    assert controller.state == STATE_IDLE


def test_press_while_transcribing_is_ignored() -> None:
    controller, client, _injector, _lines = make_controller()
    controller.set_state(STATE_TRANSCRIBING, "busy")
    controller.on_press()
    drain(controller)
    assert client.calls == []
    assert controller.state == STATE_TRANSCRIBING


def test_record_start_error_sets_error_state_and_clears_after_timeout() -> None:
    now = [100.0]
    client = FakeClient(
        record_error=DaemonClientError(
            "asr-daemon error (audio_unavailable): PortAudio missing. Fix: sudo apt install -y libportaudio2"
        )
    )
    controller, _client, injector, lines = make_controller(
        client=client, clock=lambda: now[0]
    )
    controller.on_press()
    drain(controller)

    assert controller.state == STATE_ERROR
    assert any("libportaudio2" in line for line in lines)
    assert injector.injected == []

    now[0] += 2.0
    controller._maybe_clear_error()
    assert controller.state == STATE_ERROR
    now[0] += 1.5
    controller._maybe_clear_error()
    assert controller.state == STATE_IDLE

    # Next press works normally after an error.
    controller.set_state(STATE_IDLE)
    controller.on_press()
    controller.on_release()
    drain(controller)
    # FakeClient still raises on record_start; state returns to error.
    assert controller.state == STATE_ERROR


def test_record_stop_error_sets_error_and_does_not_inject() -> None:
    client = FakeClient(stop_error=DaemonClientError("timed out"))
    controller, _client, injector, lines = make_controller(client=client)
    controller.on_press()
    drain(controller)
    controller.on_release()
    drain(controller)
    assert controller.state == STATE_ERROR
    assert any("timed out" in line for line in lines)
    assert injector.injected == []


def test_empty_transcript_skips_injection() -> None:
    client = FakeClient(transcript="", language="ne")
    controller, _client, injector, lines = make_controller(client=client)
    controller.on_press()
    controller.on_release()
    drain(controller)
    assert injector.injected == []
    assert controller.state == STATE_IDLE
    assert any("No speech detected" in line for line in lines)


def test_injection_failure_and_exception_set_error_without_crashing() -> None:
    controller, _client, injector, lines = make_controller(
        injector=FakeInjector(result=False)
    )
    controller.on_press()
    controller.on_release()
    drain(controller)
    assert injector.injected == ["नमस्ते hello"]
    assert controller.state == STATE_ERROR
    assert any("injection failed" in line for line in lines)

    controller2, _client2, injector2, lines2 = make_controller(
        injector=FakeInjector(result=RuntimeError("boom"))
    )
    controller2.on_press()
    controller2.on_release()
    drain(controller2)
    assert controller2.state == STATE_ERROR
    assert any("Injection error: boom" in line for line in lines2)


def test_listener_start_failure_propagates_hotkey_error() -> None:
    controller, _client, _injector, _lines = make_controller(
        listener_factory=ListenerThatFails
    )
    with pytest.raises(HotkeyError) as excinfo:
        controller.start()
    assert "/dev/input/event3" in str(excinfo.value)


def test_request_stop_interrupts_run_loop() -> None:
    controller, _client, _injector, _lines = make_controller()
    timer = threading.Timer(0.15, controller.request_stop, args=("test",))
    timer.start()
    started = time.monotonic()
    controller.run()
    timer.join(timeout=2)
    assert time.monotonic() - started < 2.0


def test_tray_optional_helpers() -> None:
    from ne_asr.tray import StatusTray, create_tray

    tray = StatusTray()
    tray.set_state("recording", "test")  # safe before start
    assert tray.state == "recording"
    tray.stop()

    # pystray's Gtk backend needs Gtk 3.0. When the whole suite runs in one
    # process, collecting test_ui.py imports ne_asr.ui, which loads Gtk 4.0
    # first ("Namespace Gtk is already loaded with version 4.0"), so pystray
    # cannot import here even though it is installed. Skip only that case;
    # otherwise a missing optional dependency must fail loudly.
    try:
        import PIL  # noqa: F401
        import pystray  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - optional extras
        pytest.skip(f"optional tray deps unavailable in this process: {exc}")

    created = create_tray(hotkey_name="right_alt")
    assert created is not None  # pystray/Pillow are installed in the venv
    created.stop()


# ---------------------------------------------------------------------------
# Multi-action shortcuts, manual controls, listener swapping
# ---------------------------------------------------------------------------


class FakeActionListener:
    def __init__(self, on_action_down, on_action_up) -> None:
        self.on_action_down = on_action_down
        self.on_action_up = on_action_up
        self.started = False
        self.stop_calls = 0

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stop_calls += 1


class ActionListenerThatFails:
    def __init__(self, on_action_down, on_action_up) -> None:
        pass

    def start(self) -> None:
        raise HotkeyError("Permission denied reading keyboard device(s): /dev/input/event3")

    def stop(self) -> None:
        pass


class ToggleActionFactory:
    """Action listener factory that can be switched between working/failing."""

    def __init__(self, error_message: str = "device busy") -> None:
        self.fail = False
        self.error_message = error_message
        self.listeners: list[FakeActionListener] = []
        self.calls = 0

    def __call__(self, on_action_down, on_action_up):
        self.calls += 1
        if self.fail:
            raise HotkeyError(self.error_message)
        listener = FakeActionListener(on_action_down, on_action_up)
        self.listeners.append(listener)
        return listener


def test_action_listener_dispatches_all_actions_and_callbacks() -> None:
    factory = ToggleActionFactory()
    states: list[tuple[str, str]] = []
    transcripts: list[tuple[str, str, int]] = []
    controller, client, injector, lines = make_controller(
        action_listener_factory=factory,
        on_state=lambda state, message: states.append((state, message)),
        on_transcript=lambda text, lang, duration: transcripts.append(
            (text, lang, duration)
        ),
    )
    controller.start()
    listener = factory.listeners[0]
    assert listener.started
    assert states == [(STATE_IDLE, "ready")]

    # Push-to-talk: press starts, release stops and injects.
    listener.on_action_down("push_to_talk")
    drain(controller)
    assert controller.state == STATE_RECORDING
    assert controller._source == RECORDING_SOURCE_PUSH_TO_TALK
    listener.on_action_up("push_to_talk")
    drain(controller)
    assert controller.state == STATE_IDLE
    assert injector.injected == ["नमस्ते hello"]
    assert transcripts == [("नमस्ते hello", "mixed", 1000)]
    assert [state for state, _ in states] == [
        STATE_IDLE,
        STATE_RECORDING,
        STATE_TRANSCRIBING,
        STATE_IDLE,
    ]

    # Start listening (manual) and stop with the stop shortcut.
    listener.on_action_down("start_listening")
    drain(controller)
    assert controller.state == STATE_RECORDING
    assert controller._source == RECORDING_SOURCE_MANUAL
    listener.on_action_up("start_listening")  # release is ignored for manual
    drain(controller)
    assert controller.state == STATE_RECORDING
    listener.on_action_down("stop_listening")
    drain(controller)
    assert controller.state == STATE_IDLE
    assert injector.injected == ["नमस्ते hello", "नमस्ते hello"]

    # Toggle starts when idle and stops + injects when recording.
    listener.on_action_down("toggle_listening")
    drain(controller)
    assert controller.state == STATE_RECORDING
    listener.on_action_down("toggle_listening")
    drain(controller)
    assert controller.state == STATE_IDLE
    assert len(injector.injected) == 3

    # Unknown action names and non-PTT releases are ignored.
    calls_before = len(client.calls)
    listener.on_action_down("not_an_action")
    listener.on_action_up("start_listening")
    drain(controller)
    assert len(client.calls) == calls_before
    assert controller.state == STATE_IDLE

    controller.stop()
    assert listener.stop_calls == 1


def test_manual_recording_ignores_push_to_talk_release() -> None:
    factory = ToggleActionFactory()
    controller, client, injector, _lines = make_controller(
        action_listener_factory=factory
    )
    controller.start()
    listener = factory.listeners[0]

    listener.on_action_down("start_listening")
    drain(controller)
    assert controller.state == STATE_RECORDING
    listener.on_action_down("push_to_talk")
    listener.on_action_up("push_to_talk")
    drain(controller)
    assert controller.state == STATE_RECORDING
    assert [call[0]["cmd"] for call in client.calls] == ["record_start"]
    assert injector.injected == []

    listener.on_action_down("stop_listening")
    drain(controller)
    assert controller.state == STATE_IDLE
    assert injector.injected == ["नमस्ते hello"]


def test_ui_stop_button_previews_transcript_without_injecting() -> None:
    factory = ToggleActionFactory()
    transcripts: list[tuple[str, str, int]] = []
    controller, client, injector, lines = make_controller(
        action_listener_factory=factory,
        on_transcript=lambda text, lang, duration: transcripts.append(
            (text, lang, duration)
        ),
    )
    controller.start()
    listener = factory.listeners[0]
    listener.on_action_down("push_to_talk")
    drain(controller)
    assert controller._source == RECORDING_SOURCE_PUSH_TO_TALK

    controller.request_stop_listening(inject=False)
    drain(controller)
    assert controller.state == STATE_IDLE
    assert injector.injected == []
    assert transcripts == [("नमस्ते hello", "mixed", 1000)]
    assert any(
        "Transcript shown in the UI; not inserted into the focused window." in line
        for line in lines
    )
    assert any("transcript ready (12 characters, not inserted)" in line for line in lines)

    # The push-to-talk key release after the stop is ignored (already idle).
    listener.on_action_up("push_to_talk")
    drain(controller)
    assert injector.injected == []
    assert [call[0]["cmd"] for call in client.calls] == [
        "record_start",
        "record_stop",
    ]

    # Toggle shortcut still injects when used to stop a recording.
    listener.on_action_down("start_listening")
    drain(controller)
    listener.on_action_down("toggle_listening")
    drain(controller)
    assert injector.injected == ["नमस्ते hello"]
    assert len(transcripts) == 2


def test_ui_stop_preview_empty_transcript_message() -> None:
    client = FakeClient(transcript="  ", language="ne")
    transcripts: list[tuple[str, str, int]] = []
    controller, _client, injector, lines = make_controller(
        client=client,
        action_listener_factory=ToggleActionFactory(),
        on_transcript=lambda text, lang, duration: transcripts.append(
            (text, lang, duration)
        ),
    )
    controller.start()
    controller.request_start()
    drain(controller)
    controller.request_stop_listening(inject=False)
    drain(controller)
    assert controller.state == STATE_IDLE
    assert injector.injected == []
    assert transcripts == [("  ", "ne", 1000)]
    assert any("No speech detected." in line for line in lines)
    assert not any("nothing injected" in line for line in lines)


def test_action_callbacks_that_raise_do_not_break_controller() -> None:
    def broken(*_args) -> None:
        raise RuntimeError("callback bug")

    controller = InjectorController(
        client=FakeClient(),  # type: ignore[arg-type]
        injector=FakeInjector(),  # type: ignore[arg-type]
        action_listener_factory=ToggleActionFactory(),
        out=broken,
        clock=time.monotonic,
        on_state=broken,
        on_transcript=broken,
    )
    controller.start()
    controller.request_start()
    drain(controller)
    controller.request_stop_listening(inject=False)
    drain(controller)
    assert controller.state == STATE_IDLE


def test_start_non_strict_reports_listener_error_and_keeps_running() -> None:
    controller, _client, injector, lines = make_controller(
        action_listener_factory=ActionListenerThatFails
    )
    controller.start(strict_hotkey=False)
    assert controller.state == STATE_IDLE
    assert isinstance(controller.listener_error, HotkeyError)
    assert "/dev/input/event3" in str(controller.listener_error)
    assert controller.listener_fallback_active is False
    assert any("Shortcut listener unavailable" in line for line in lines)

    # Manual events still work without a listener (UI buttons).
    controller.request_start()
    drain(controller)
    assert controller.state == STATE_RECORDING
    controller.request_stop_listening(inject=False)
    drain(controller)
    assert injector.injected == []
    assert controller.state == STATE_IDLE
    controller.stop()


def test_start_strict_failure_resets_started_for_retry() -> None:
    factory = ToggleActionFactory()
    factory.fail = True
    controller, _client, _injector, _lines = make_controller(
        action_listener_factory=factory
    )
    with pytest.raises(HotkeyError):
        controller.start()
    assert controller.listener_error is not None
    assert controller.state == STATE_IDLE
    factory.fail = False
    controller.start()  # not blocked by the earlier failed attempt
    assert len(factory.listeners) == 1
    assert factory.listeners[0].started
    assert controller.listener_error is None
    controller.stop()


def test_suspend_and_restart_listener() -> None:
    factory = ToggleActionFactory()
    controller, _client, injector, _lines = make_controller(
        action_listener_factory=factory
    )
    controller.start()
    first = factory.listeners[0]
    controller.suspend_listener()
    assert first.stop_calls == 1

    controller.restart_listener(None)
    second = factory.listeners[1]
    assert second.started
    assert controller.listener_error is None
    assert controller.listener_fallback_active is False
    second.on_action_down("start_listening")
    drain(controller)
    second.on_action_down("stop_listening")
    drain(controller)
    assert injector.injected == ["नमस्ते hello"]
    controller.stop()


def test_restart_listener_falls_back_to_last_good_and_retries() -> None:
    good_factory = ToggleActionFactory()
    new_factory = ToggleActionFactory("new shortcuts unavailable")
    controller, _client, injector, lines = make_controller(
        action_listener_factory=good_factory
    )
    controller.start()
    good1 = good_factory.listeners[0]

    # A failing replacement keeps the last good listener active.
    new_factory.fail = True
    controller.restart_listener(new_factory, strict=False)
    assert controller.listener_error is not None
    assert "new shortcuts unavailable" in str(controller.listener_error)
    assert controller.listener_fallback_active is True
    assert good1.stop_calls == 1
    assert len(good_factory.listeners) == 2
    good2 = good_factory.listeners[1]
    assert good2.started
    assert any("previous shortcuts remain active" in line for line in lines)
    good2.on_action_down("start_listening")
    drain(controller)
    good2.on_action_down("stop_listening")
    drain(controller)
    assert injector.injected == ["नमस्ते hello"]

    # Retrying while the new factory still fails restores the fallback again
    # (it does not leave the user without shortcuts).
    controller.restart_listener(None, strict=False)
    assert controller.listener_fallback_active is True
    assert good2.stop_calls == 1
    good3 = good_factory.listeners[2]
    assert good3.started
    assert new_factory.listeners == []

    # Once the new factory works, retry activates it and clears the fallback.
    new_factory.fail = False
    controller.restart_listener(None, strict=False)
    assert controller.listener_error is None
    assert controller.listener_fallback_active is False
    assert good3.stop_calls == 1
    new_listener = new_factory.listeners[0]
    assert new_listener.started
    assert len(good_factory.listeners) == 3

    # The newly activated listener is wired to the controller callbacks.
    new_listener.on_action_down("start_listening")
    drain(controller)
    new_listener.on_action_down("stop_listening")
    drain(controller)
    assert injector.injected == ["नमस्ते hello", "नमस्ते hello"]
    controller.stop()
    assert new_listener.stop_calls == 1


def test_restart_listener_strict_raises_after_restoring_fallback() -> None:
    factory_a = ToggleActionFactory()
    factory_b = ToggleActionFactory()
    failing = ToggleActionFactory("third factory failed")
    failing.fail = True
    controller, _client, _injector, _lines = make_controller(
        action_listener_factory=factory_a
    )
    controller.start()
    controller.restart_listener(factory_b)
    assert controller.listener_error is None
    assert len(factory_b.listeners) == 1

    with pytest.raises(HotkeyError) as excinfo:
        controller.restart_listener(failing, strict=True)
    assert "third factory failed" in str(excinfo.value)
    assert controller.listener_error is not None
    assert controller.listener_fallback_active is True
    # The last good factory (B), not the initial one (A), was restored.
    assert len(factory_a.listeners) == 1
    assert len(factory_b.listeners) == 2
    assert factory_b.listeners[-1].started
    controller.stop()


def test_restart_listener_falls_back_to_legacy_single_factory() -> None:
    single_listeners: list[FakeListener] = []

    def single_factory(on_press, on_release):
        listener = FakeListener(on_press, on_release)
        single_listeners.append(listener)
        return listener

    failing = ToggleActionFactory()
    failing.fail = True
    controller, _client, injector, _lines = make_controller(
        listener_factory=single_factory
    )
    controller.start()
    assert single_listeners[0].started

    controller.restart_listener(failing, strict=False)
    assert controller.listener_fallback_active is True
    assert controller.listener_error is not None
    assert len(single_listeners) == 2
    restored = single_listeners[1]
    assert restored.started
    restored.on_press()
    restored.on_release()
    drain(controller)
    assert injector.injected == ["नमस्ते hello"]
    controller.stop()


def test_restart_listener_without_previous_factory_has_no_fallback() -> None:
    failing = ToggleActionFactory()
    failing.fail = True
    controller, _client, _injector, lines = make_controller()
    controller.start()
    with pytest.raises(HotkeyError):
        controller.restart_listener(failing, strict=True)
    assert controller.listener_fallback_active is False
    assert controller.listener_error is not None
    assert any("Shortcut listener unavailable" in line for line in lines)
    controller.stop()


def test_restart_listener_fallback_restore_failure_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    factory_a = ToggleActionFactory()
    factory_b = ToggleActionFactory("new factory failed")
    factory_b.fail = True
    controller, _client, _injector, lines = make_controller(
        action_listener_factory=factory_a
    )
    controller.start()
    factory_a.fail = True  # the last-good listener can no longer start either
    controller.restart_listener(factory_b, strict=False)
    assert controller.listener_fallback_active is False
    assert controller.listener_error is not None
    assert "new factory failed" in str(controller.listener_error)
    assert any("Shortcut listener unavailable" in line for line in lines)
    assert any("Previous shortcut listener could not be restarted" in record.message for record in caplog.records)
    controller.stop()


# ---------------------------------------------------------------------------
# DaemonClient + ensure_daemon
# ---------------------------------------------------------------------------


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def test_daemon_client_times_out_against_silent_server() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    stop = threading.Event()

    def serve() -> None:
        conn, _addr = server.accept()
        try:
            conn.recv(1024)
            stop.wait(2.0)
        finally:
            conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        client = DaemonClient(port=port)
        started = time.monotonic()
        with pytest.raises(DaemonClientError) as excinfo:
            client.request({"cmd": "ping"}, timeout=0.4)
        elapsed = time.monotonic() - started
        assert "Timed out" in str(excinfo.value)
        assert 0.3 <= elapsed < 1.5
    finally:
        stop.set()
        server.close()
        thread.join(timeout=2)


def test_daemon_client_cancel_event_aborts_wait() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    stop = threading.Event()
    accepted = threading.Event()

    def serve() -> None:
        conn, _addr = server.accept()
        accepted.set()
        try:
            conn.recv(1024)
            stop.wait(3.0)
        finally:
            conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    cancel = threading.Event()
    timer = threading.Timer(0.2, cancel.set)
    timer.start()
    try:
        client = DaemonClient(port=port)
        started = time.monotonic()
        with pytest.raises(DaemonClientError) as excinfo:
            client.request({"cmd": "record_stop"}, timeout=10.0, cancel_event=cancel)
        assert "Cancelled" in str(excinfo.value)
        assert time.monotonic() - started < 2.0
    finally:
        timer.cancel()
        stop.set()
        server.close()
        thread.join(timeout=2)


def test_daemon_client_round_trip_with_real_daemon() -> None:
    class FakeRecorder:
        sample_rate = 16000

        def start(self) -> None:
            pass

        def stop_and_trim(self) -> np.ndarray:
            return np.ones(1600, dtype=np.float32)

        def abort(self) -> None:
            pass

    class FakeTranscriber:
        def transcribe(self, audio: np.ndarray):
            return "नमस्ते hello", {"language": "ne", "language_label": "mixed"}

    holder: dict[str, Any] = {"ready": threading.Event()}

    def run_daemon() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        daemon = ASRDaemon(
            port=0,
            transcriber=FakeTranscriber(),
            recorder_factory=lambda: FakeRecorder(),
        )

        async def main() -> None:
            await daemon.start()
            holder["daemon"] = daemon
            holder["loop"] = loop
            holder["ready"].set()
            await daemon._shutdown_event.wait()
            await daemon.shutdown()

        try:
            loop.run_until_complete(main())
        finally:
            loop.close()

    thread = threading.Thread(target=run_daemon, daemon=True)
    thread.start()
    assert holder["ready"].wait(5.0), "daemon did not start"
    port = holder["daemon"].bound_port
    try:
        client = DaemonClient(port=port)
        assert client.ping()
        assert client.request_ok({"cmd": "record_start"}) == {"ok": True}
        response = client.request_ok({"cmd": "record_stop"}, timeout=5.0)
        assert response["text"] == "नमस्ते hello"
        assert response["language"] == "mixed"
        assert response["duration_ms"] == 100

        with pytest.raises(DaemonClientError) as excinfo:
            client.request_ok({"cmd": "dance"})
        assert "unknown_command" in str(excinfo.value)

        assert client.request({"cmd": "shutdown"}) == {
            "ok": True,
            "shutting_down": True,
        }
        thread.join(timeout=5.0)
        assert not thread.is_alive(), "daemon thread did not exit after shutdown"
    finally:
        if thread.is_alive():
            loop = holder.get("loop")
            daemon = holder.get("daemon")
            if loop is not None and daemon is not None:
                with contextlib.suppress(Exception):
                    loop.call_soon_threadsafe(daemon.request_shutdown)
            thread.join(timeout=3.0)


def test_ensure_daemon_starts_real_daemon_and_reuses_existing(tmp_path: Path) -> None:
    port = _free_port()
    log_path = tmp_path / "daemon.log"
    client = DaemonClient(port=port)
    owned, process = ensure_daemon(port, client=client, log_path=log_path)
    assert owned is True
    assert process is not None
    try:
        assert client.ping()
        assert log_path.exists()

        # A second call must detect the running daemon and not spawn another.
        owned_again, process_again = ensure_daemon(
            port, client=client, log_path=log_path
        )
        assert owned_again is False
        assert process_again is None
        assert process.poll() is None
    finally:
        _stop_owned_daemon(client, process)

    assert process.poll() is not None, "daemon did not exit after shutdown"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))


def test_ensure_daemon_reports_immediate_exit_with_log_tail(tmp_path: Path) -> None:
    log_path = tmp_path / "daemon.log"

    def failing_spawn(port: int, log: Path) -> subprocess.Popen[Any]:
        log.write_text("error: could not listen on 127.0.0.1: Address already in use\n")
        return subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(7)"])

    with pytest.raises(DaemonClientError) as excinfo:
        ensure_daemon(
            1,  # nothing listens on port 1; ping fails fast
            log_path=log_path,
            spawn=failing_spawn,
            startup_timeout=2.0,
        )
    message = str(excinfo.value)
    assert "exited immediately (code 7)" in message
    assert "Address already in use" in message
    assert "scripts/run_daemon.sh" in message


# ---------------------------------------------------------------------------
# Live (partial) transcript polling
# ---------------------------------------------------------------------------


def _fast_partial_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Speed the poll interval up so partial tests run in milliseconds."""
    from ne_asr import injector as injector_module

    monkeypatch.setattr(injector_module, "PARTIAL_POLL_INTERVAL_S", 0.03)


def test_partial_polling_delivers_live_transcripts_while_recording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_partial_polling(monkeypatch)

    class PartialClient(FakeClient):
        def __init__(self) -> None:
            super().__init__()
            self.partial_requests = 0
            self.sequence = [
                {
                    "ok": True,
                    "partial": True,
                    "text": "नमस्ते",
                    "language": "ne",
                    "duration_ms": 800,
                },
                {
                    "ok": True,
                    "partial": True,
                    "text": "नमस्ते लाइभ",
                    "language": "ne",
                    "duration_ms": 1600,
                },
            ]

        def request(self, message, *, timeout=10.0, cancel_event=None):
            assert message["cmd"] == protocol.CMD_RECORD_PARTIAL
            self.partial_requests += 1
            if self.sequence:
                return dict(self.sequence.pop(0))
            return {"ok": True, "partial": False}

    partials: list[tuple[str, str, int]] = []
    controller, client, injector, _lines = make_controller(
        client=PartialClient(),
        on_partial=lambda text, lang, duration: partials.append(
            (text, lang, duration)
        ),
    )
    controller.start()
    controller.on_press()
    drain(controller)
    assert controller.state == STATE_RECORDING

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and len(partials) < 2:
        time.sleep(0.02)
    assert partials[0] == ("नमस्ते", "ne", 800)
    assert partials[1] == ("नमस्ते लाइभ", "ne", 1600)

    controller.on_release()
    drain(controller)
    assert controller.state == STATE_IDLE
    assert injector.injected == ["नमस्ते hello"]

    # Polling stops with the recording: no further record_partial requests.
    requests_at_stop = client.partial_requests  # type: ignore[attr-defined]
    time.sleep(0.15)
    assert client.partial_requests == requests_at_stop  # type: ignore[attr-defined]
    controller.stop()


def test_partial_polling_stops_when_daemon_lacks_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_partial_polling(monkeypatch)

    class OldDaemonClient(FakeClient):
        def request(self, message, *, timeout=10.0, cancel_event=None):
            return {
                "ok": False,
                "error": "unknown_command",
                "message": "no record_partial here",
            }

    partials: list[Any] = []
    controller, _client, injector, lines = make_controller(
        client=OldDaemonClient(),
        on_partial=lambda *args: partials.append(args),
    )
    controller.start()
    controller.on_press()
    drain(controller)
    assert controller.state == STATE_RECORDING
    time.sleep(0.2)  # several poll attempts against an "old" daemon

    controller.on_release()
    drain(controller)
    assert controller.state == STATE_IDLE
    assert partials == []
    assert injector.injected == ["नमस्ते hello"]
    # Losing live-preview support never breaks dictation itself.
    assert controller.state == STATE_IDLE
    controller.stop()


def test_no_partial_polling_without_a_consumer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_partial_polling(monkeypatch)
    controller, client, injector, _lines = make_controller()
    controller.start()
    controller.on_press()
    drain(controller)
    assert controller.state == STATE_RECORDING
    time.sleep(0.15)

    controller.on_release()
    drain(controller)
    assert controller.state == STATE_IDLE
    # No on_partial callback -> the controller never polls record_partial.
    assert client.requests == []
    assert injector.injected == ["नमस्ते hello"]
    controller.stop()


def test_partial_callback_exceptions_do_not_break_dictation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fast_partial_polling(monkeypatch)

    def broken_partial(*_args: Any) -> None:
        raise RuntimeError("UI exploded")

    partial_calls = {"count": 0}

    class CountingClient(FakeClient):
        def request(self, message, *, timeout=10.0, cancel_event=None):
            partial_calls["count"] += 1
            return {
                "ok": True,
                "partial": True,
                "text": "लाइभ",
                "language": "ne",
                "duration_ms": 500,
            }

    controller, _client, injector, _lines = make_controller(
        client=CountingClient(), on_partial=broken_partial
    )
    controller.start()
    controller.on_press()
    drain(controller)
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and partial_calls["count"] == 0:
        time.sleep(0.02)
    assert partial_calls["count"] > 0

    controller.on_release()
    drain(controller)
    assert controller.state == STATE_IDLE
    assert injector.injected == ["नमस्ते hello"]
    controller.stop()
