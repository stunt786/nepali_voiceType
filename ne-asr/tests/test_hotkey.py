"""Unit tests for hotkey backends: pynput dedupe, evdev filtering, selection."""

from __future__ import annotations

import time
import types
from dataclasses import dataclass, field

import pytest

from ne_asr import hotkey as hotkey_pkg
from ne_asr.config import HotkeyBinding, hotkey_binding
from ne_asr.hotkey import (
    EvdevHotkeyListener,
    HotkeyError,
    PynputHotkeyListener,
    UDEV_RULE,
    create_hotkey_listener,
)
from ne_asr.hotkey import linux_evdev


# ---------------------------------------------------------------------------
# pynput backend
# ---------------------------------------------------------------------------


class FakeKeyboard:
    class Key:
        alt_r = object()
        a = object()
        ctrl_l = object()

    last_listener = None

    class Listener:
        def __init__(self, on_press, on_release):
            self.on_press = on_press
            self.on_release = on_release
            self.started = False
            self.stopped = False
            FakeKeyboard.last_listener = self

        def start(self):
            self.started = True

        def stop(self):
            self.stopped = True


def test_pynput_press_release_dedupes_auto_repeat() -> None:
    events: list[str] = []
    listener = PynputHotkeyListener(
        hotkey_binding({}),
        lambda: events.append("press"),
        lambda: events.append("release"),
        keyboard_module=FakeKeyboard,
    )
    listener.start()
    fake = FakeKeyboard.last_listener
    assert fake.started and listener.running

    # Key-down, auto-repeat key-down, unrelated key
    fake.on_press(FakeKeyboard.Key.alt_r)
    fake.on_press(FakeKeyboard.Key.alt_r)
    fake.on_press(FakeKeyboard.Key.a)
    assert events == ["press"]
    # Key-up twice and unrelated key-up
    fake.on_release(FakeKeyboard.Key.a)
    fake.on_release(FakeKeyboard.Key.alt_r)
    fake.on_release(FakeKeyboard.Key.alt_r)
    assert events == ["press", "release"]

    # Second press/release cycle works again.
    fake.on_press(FakeKeyboard.Key.alt_r)
    fake.on_release(FakeKeyboard.Key.alt_r)
    assert events == ["press", "release", "press", "release"]

    listener.stop()
    assert fake.stopped
    assert not listener.running
    listener.stop()  # idempotent


def test_pynput_unknown_key_raises_actionable_error() -> None:
    binding = HotkeyBinding(
        name="weird", pynput_key="does_not_exist", evdev_name="KEY_X", evdev_code=1
    )
    listener = PynputHotkeyListener(
        binding, lambda: None, lambda: None, keyboard_module=FakeKeyboard
    )
    with pytest.raises(HotkeyError) as excinfo:
        listener.start()
    assert "does_not_exist" in str(excinfo.value)


def test_pynput_listener_start_failure_wrapped() -> None:
    class BrokenKeyboard:
        class Key:
            alt_r = object()

        class Listener:
            def __init__(self, on_press, on_release):
                pass

            def start(self):
                raise OSError("X connection broken")

    listener = PynputHotkeyListener(
        hotkey_binding({}),
        lambda: None,
        lambda: None,
        keyboard_module=BrokenKeyboard,
    )
    with pytest.raises(HotkeyError) as excinfo:
        listener.start()
    assert "X connection broken" in str(excinfo.value)
    assert listener.running is False


# ---------------------------------------------------------------------------
# evdev backend
# ---------------------------------------------------------------------------


@dataclass
class FakeInputEvent:
    type: int
    code: int
    value: int


@dataclass
class FakeEvdevDevice:
    path: str
    keys: list[int] = field(default_factory=list)
    open_error: Exception | None = None
    events: list[FakeInputEvent] = field(default_factory=list)
    closed: bool = False

    def capabilities(self, absinfo: bool = False):
        return {1: list(self.keys)}

    def read(self):
        events, self.events = self.events, []
        return events

    def close(self):
        self.closed = True


class FakeEvdev:
    ecodes = types.SimpleNamespace(EV_KEY=1)

    def __init__(self, devices: list[FakeEvdevDevice]):
        self._devices = {d.path: d for d in devices}

    def list_devices(self):
        return list(self._devices)

    def InputDevice(self, path: str):
        device = self._devices[path]
        if device.open_error is not None:
            raise device.open_error
        return device


def test_evdev_handle_event_dedupes_repeat_and_filters_other_keys() -> None:
    events: list[str] = []
    listener = EvdevHotkeyListener(
        hotkey_binding({}),
        lambda: events.append("press"),
        lambda: events.append("release"),
        evdev_module=FakeEvdev([]),
    )
    listener._evdev = FakeEvdev([])

    listener.handle_event(1, 100, 1)  # KEY_RIGHTALT down
    listener.handle_event(1, 100, 2)  # auto-repeat
    listener.handle_event(1, 100, 2)
    assert events == ["press"]

    listener.handle_event(1, 30, 1)  # KEY_A down (ignored)
    listener.handle_event(1, 30, 0)
    listener.handle_event(0, 100, 1)  # EV_SYN (ignored)
    assert events == ["press"]

    listener.handle_event(1, 100, 0)  # release
    listener.handle_event(1, 100, 0)  # duplicate release
    assert events == ["press", "release"]


def test_evdev_start_filters_devices_supporting_right_alt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keyboard = FakeEvdevDevice("/dev/input/event3", keys=[1, 30, 100])
    mouse = FakeEvdevDevice("/dev/input/event4", keys=[1, 272, 273])
    fake = FakeEvdev([keyboard, mouse])

    monkeypatch.setattr(
        linux_evdev.select, "select", lambda r, w, x, timeout: (time.sleep(0.01) or ([], [], []))
    )

    events: list[str] = []
    listener = EvdevHotkeyListener(
        hotkey_binding({}),
        lambda: events.append("press"),
        lambda: events.append("release"),
        evdev_module=fake,
    )
    listener.start()
    assert listener.running
    assert listener._devices == [keyboard]
    assert mouse.closed is True
    listener.stop()
    assert not listener.running
    assert keyboard.closed is True
    assert listener._devices == []


def test_evdev_permission_denied_gives_exact_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    denied = FakeEvdevDevice(
        "/dev/input/event3", keys=[100], open_error=PermissionError("denied")
    )
    listener = EvdevHotkeyListener(
        hotkey_binding({}),
        lambda: None,
        lambda: None,
        evdev_module=FakeEvdev([denied]),
    )
    with pytest.raises(HotkeyError) as excinfo:
        listener.start()
    message = str(excinfo.value)
    assert "/dev/input/event3" in message
    assert 'sudo usermod -aG input "$USER"' in message
    assert "99-ne-asr-input.rules" in message
    assert UDEV_RULE in message
    assert listener.running is False


def test_evdev_no_matching_keyboard_gives_actionable_error() -> None:
    mouse = FakeEvdevDevice("/dev/input/event4", keys=[1, 272])
    listener = EvdevHotkeyListener(
        hotkey_binding({}),
        lambda: None,
        lambda: None,
        evdev_module=FakeEvdev([mouse]),
    )
    with pytest.raises(HotkeyError) as excinfo:
        listener.start()
    message = str(excinfo.value)
    assert "KEY_RIGHTALT" in message
    assert "input" in message
    assert mouse.closed is True


def test_evdev_udev_rule_contents() -> None:
    assert 'KERNEL=="event*"' in UDEV_RULE
    assert 'GROUP="input"' in UDEV_RULE
    assert 'MODE="0660"' in UDEV_RULE
    assert linux_evdev.UDEV_RULE_PATH == "/etc/udev/rules.d/99-ne-asr-input.rules"


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def test_create_hotkey_listener_selects_by_session() -> None:
    listener = create_hotkey_listener(
        env={"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"},
        on_press=lambda: None,
        on_release=lambda: None,
    )
    assert isinstance(listener, PynputHotkeyListener)

    listener = create_hotkey_listener(
        env={"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"},
        on_press=lambda: None,
        on_release=lambda: None,
    )
    assert isinstance(listener, EvdevHotkeyListener)

    # Explicit override works in both directions.
    listener = create_hotkey_listener(
        env={"XDG_SESSION_TYPE": "wayland", "NE_ASR_HOTKEY_BACKEND": "pynput"},
        on_press=lambda: None,
        on_release=lambda: None,
    )
    assert isinstance(listener, PynputHotkeyListener)

    with pytest.raises(HotkeyError):
        create_hotkey_listener(
            env={"XDG_SESSION_TYPE": "x11", "NE_ASR_HOTKEY_BACKEND": "magic"},
            on_press=lambda: None,
            on_release=lambda: None,
        )
