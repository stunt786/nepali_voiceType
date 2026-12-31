"""Tests for multi-action shortcut listeners and chord tracking."""

from __future__ import annotations

import time
import types
from dataclasses import dataclass, field

import pytest

from ne_asr.hotkey import (
    ChordTracker,
    EvdevActionHotkeyListener,
    HotkeyError,
    PynputActionHotkeyListener,
    create_action_listener,
    hotkey_backend_name,
)
from ne_asr.hotkey import actions as actions_module
from ne_asr.shortcuts import default_shortcut_bindings, parse_shortcut


# ---------------------------------------------------------------------------
# ChordTracker
# ---------------------------------------------------------------------------


def test_chord_tracker_press_release_and_auto_repeat() -> None:
    tracker = ChordTracker(
        {
            "toggle": ("ctrl", "alt", "space"),
            "push_to_talk": ("alt_r",),
        }
    )
    assert tracker.press("ctrl") == []
    assert tracker.press("alt") == []
    assert tracker.press("space") == ["toggle"]
    assert tracker.active_actions == frozenset({"toggle"})

    # Auto-repeat key-down for an already active chord does nothing.
    assert tracker.press("space") == []
    assert tracker.press("ctrl") == []
    assert tracker.press("unrelated") == []

    # Any required key release ends the chord once.
    assert tracker.release("alt") == ["toggle"]
    assert tracker.release("alt") == []
    assert tracker.release("ctrl") == []
    assert tracker.release("space") == []
    assert tracker.active_actions == frozenset()

    # A fresh press cycle triggers again.
    assert tracker.press("ctrl") == []
    assert tracker.press("alt") == []
    assert tracker.press("space") == ["toggle"]
    assert tracker.release("space") == ["toggle"]
    assert tracker.release("ctrl") == []
    assert tracker.release("alt") == []


def test_chord_tracker_single_key_and_reset() -> None:
    tracker = ChordTracker({"ptt": ("right_alt",), "start": ()})
    assert tracker.press("right_alt") == ["ptt"]
    assert tracker.press("right_alt") == []
    assert tracker.release("right_alt") == ["ptt"]
    assert tracker.release("right_alt") == []

    assert tracker.press("right_alt") == ["ptt"]
    tracker.reset()
    assert tracker.active_actions == frozenset()
    assert tracker.release("right_alt") == []
    # Reset cleared the pressed set too, so a fresh key-down triggers.
    assert tracker.press("right_alt") == ["ptt"]


# ---------------------------------------------------------------------------
# Evdev action listener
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
        self._devices = {device.path: device for device in devices}

    def list_devices(self):
        return list(self._devices)

    def InputDevice(self, path: str):
        device = self._devices[path]
        if device.open_error is not None:
            raise device.open_error
        return device


def _record_actions() -> tuple[list[str], list[str], object, object]:
    downs: list[str] = []
    ups: list[str] = []
    return downs, ups, downs.append, ups.append


def test_evdev_action_listener_handles_all_actions() -> None:
    downs, ups, on_down, on_up = _record_actions()
    listener = EvdevActionHotkeyListener(
        default_shortcut_bindings(),
        on_action_down=on_down,
        on_action_up=on_up,
        evdev_module=FakeEvdev([]),
    )
    listener._evdev = FakeEvdev([])

    # Push-to-talk (right Alt = 100).
    listener.handle_event(1, 100, 1)
    listener.handle_event(1, 100, 2)  # auto-repeat
    listener.handle_event(1, 30, 1)  # unrelated KEY_A
    listener.handle_event(1, 30, 0)
    listener.handle_event(0, 100, 1)  # EV_SYN ignored
    assert downs == ["push_to_talk"]
    listener.handle_event(1, 100, 0)
    listener.handle_event(1, 100, 0)  # duplicate release
    assert ups == ["push_to_talk"]

    # Toggle chord (Ctrl+Alt+Space = 29, 56, 57).
    listener.handle_event(1, 29, 1)
    listener.handle_event(1, 56, 1)
    assert downs == ["push_to_talk"]
    listener.handle_event(1, 57, 1)
    listener.handle_event(1, 57, 2)
    assert downs == ["push_to_talk", "toggle_listening"]
    listener.handle_event(1, 56, 0)
    assert ups == ["push_to_talk", "toggle_listening"]
    listener.handle_event(1, 57, 0)
    listener.handle_event(1, 29, 0)
    assert len(ups) == 2

    # Start (F9 = 67) and stop (F10 = 68).
    listener.handle_event(1, 67, 1)
    listener.handle_event(1, 67, 0)
    listener.handle_event(1, 68, 1)
    listener.handle_event(1, 68, 0)
    assert downs == [
        "push_to_talk",
        "toggle_listening",
        "start_listening",
        "stop_listening",
    ]
    assert ups == [
        "push_to_talk",
        "toggle_listening",
        "start_listening",
        "stop_listening",
    ]


def test_evdev_action_listener_callback_errors_do_not_propagate() -> None:
    def broken(_action: str) -> None:
        raise RuntimeError("callback bug")

    listener = EvdevActionHotkeyListener(
        {k: v for k, v in default_shortcut_bindings().items() if k == "push_to_talk"},
        on_action_down=broken,
        on_action_up=broken,
        evdev_module=FakeEvdev([]),
    )
    listener.handle_event(1, 100, 1)
    listener.handle_event(1, 100, 0)


def test_evdev_action_listener_filters_devices_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keyboard = FakeEvdevDevice("/dev/input/event3", keys=[29, 56, 57, 100, 67, 68])
    partial = FakeEvdevDevice("/dev/input/event4", keys=[29, 56])  # no space key
    mouse = FakeEvdevDevice("/dev/input/event5", keys=[272, 273])
    fake = FakeEvdev([keyboard, partial, mouse])

    def fake_select(readables, _w, _x, _timeout):
        time.sleep(0.01)
        ready = [device for device in readables if device.events]
        return (ready, [], [])

    monkeypatch.setattr(actions_module.select, "select", fake_select)

    downs, ups, on_down, on_up = _record_actions()
    listener = EvdevActionHotkeyListener(
        default_shortcut_bindings(),
        on_action_down=on_down,
        on_action_up=on_up,
        evdev_module=fake,
    )
    listener.start()
    try:
        assert listener.running
        assert listener._devices == [keyboard]
        assert partial.closed and mouse.closed

        # Feed a real event through the device list and let the thread process it.
        keyboard.events.append(FakeInputEvent(1, 67, 1))
        deadline = time.monotonic() + 1.0
        while not downs and time.monotonic() < deadline:
            time.sleep(0.02)
        assert downs == ["start_listening"]

        keyboard.events.append(FakeInputEvent(1, 67, 0))
        deadline = time.monotonic() + 1.0
        while not ups and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ups == ["start_listening"]
    finally:
        listener.stop()
    assert not listener.running
    assert keyboard.closed
    assert listener._devices == []


def test_evdev_action_listener_permission_denied_has_exact_fix() -> None:
    denied = FakeEvdevDevice(
        "/dev/input/event3", keys=[100], open_error=PermissionError("denied")
    )
    listener = EvdevActionHotkeyListener(
        default_shortcut_bindings(),
        on_action_down=lambda _action: None,
        on_action_up=lambda _action: None,
        evdev_module=FakeEvdev([denied]),
    )
    with pytest.raises(HotkeyError) as excinfo:
        listener.start()
    message = str(excinfo.value)
    assert "/dev/input/event3" in message
    assert 'sudo usermod -aG input "$USER"' in message
    assert "99-ne-asr-input.rules" in message
    assert not listener.running


def test_evdev_action_listener_no_matching_keyboard_error() -> None:
    mouse = FakeEvdevDevice("/dev/input/event4", keys=[1, 272])
    unreadable = FakeEvdevDevice(
        "/dev/input/event5", keys=[100], open_error=OSError("device disappeared")
    )
    listener = EvdevActionHotkeyListener(
        default_shortcut_bindings(),
        on_action_down=lambda _action: None,
        on_action_up=lambda _action: None,
        evdev_module=FakeEvdev([mouse, unreadable]),
    )
    with pytest.raises(HotkeyError) as excinfo:
        listener.start()
    message = str(excinfo.value)
    assert "No readable keyboard device supports the configured shortcuts" in message
    assert "Right Alt" in message
    assert "Ctrl + Alt + Space" in message
    assert "input" in message
    assert mouse.closed is True


def test_evdev_action_listener_no_shortcuts_is_noop() -> None:
    listener = EvdevActionHotkeyListener(
        {action: None for action in default_shortcut_bindings()},
        on_action_down=lambda _action: None,
        on_action_up=lambda _action: None,
        evdev_module=FakeEvdev([]),
    )
    listener.start()
    assert listener.running
    assert listener._evdev is None
    assert listener._devices == []
    listener.stop()
    assert not listener.running


# ---------------------------------------------------------------------------
# Pynput action listener
# ---------------------------------------------------------------------------


class FakeKeyboard:
    class Key:
        ctrl = object()
        ctrl_r = object()
        alt = object()
        alt_r = object()
        alt_gr = object()
        shift = object()
        shift_r = object()
        cmd = object()
        cmd_r = object()
        space = object()
        enter = object()
        esc = object()
        f9 = object()
        f10 = object()

    class KeyCode:
        def __init__(self, char=None, vk=None):
            self.char = char
            self.vk = vk

        def __repr__(self) -> str:
            return f"KeyCode(char={self.char!r}, vk={self.vk!r})"

    last_listener: "FakeKeyboard.Listener | None" = None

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


@pytest.fixture(autouse=True)
def _reset_fake_keyboard() -> None:
    FakeKeyboard.last_listener = None


def test_pynput_action_listener_handles_chords_and_chars() -> None:
    downs, ups, on_down, on_up = _record_actions()
    listener = PynputActionHotkeyListener(
        default_shortcut_bindings(),
        on_action_down=on_down,
        on_action_up=on_up,
        keyboard_module=FakeKeyboard,
    )
    listener.start()
    fake = FakeKeyboard.last_listener
    assert fake is not None and fake.started and listener.running

    Key = FakeKeyboard.Key
    fake.on_press(Key.ctrl)
    fake.on_press(Key.alt)
    assert downs == []
    fake.on_press(Key.space)
    assert downs == ["toggle_listening"]
    fake.on_press(Key.space)  # auto-repeat
    fake.on_press(FakeKeyboard.KeyCode(char="x"))
    assert downs == ["toggle_listening"]
    fake.on_release(Key.alt)
    assert ups == ["toggle_listening"]
    fake.on_release(Key.space)
    fake.on_release(Key.ctrl)
    fake.on_release(Key.alt)
    assert ups == ["toggle_listening"]

    # Right Alt may be reported as Key.alt_r or Key.alt_gr depending on layout.
    fake.on_press(Key.alt_r)
    assert downs[-1] == "push_to_talk"
    fake.on_release(Key.alt_r)
    assert ups[-1] == "push_to_talk"
    fake.on_press(Key.alt_gr)
    assert downs[-1] == "push_to_talk"
    fake.on_release(Key.alt_gr)
    assert ups[-1] == "push_to_talk"

    fake.on_press(Key.f9)
    fake.on_release(Key.f9)
    fake.on_press(Key.f10)
    fake.on_release(Key.f10)
    assert downs[-2:] == ["start_listening", "stop_listening"]
    assert ups[-2:] == ["start_listening", "stop_listening"]

    listener.stop()
    assert fake.stopped
    assert not listener.running
    listener.stop()  # idempotent


def test_pynput_action_listener_normalizes_shifted_and_control_chars() -> None:
    downs, ups, on_down, on_up = _record_actions()
    listener = PynputActionHotkeyListener(
        {
            "push_to_talk": None,
            "toggle_listening": None,
            "start_listening": parse_shortcut("ctrl+shift+a"),
            "stop_listening": parse_shortcut("ctrl+b"),
        },
        on_action_down=on_down,
        on_action_up=on_up,
        keyboard_module=FakeKeyboard,
    )
    Key = FakeKeyboard.Key
    # Ctrl+Shift+A is reported as an uppercase KeyCode char.
    assert listener.normalize_key(FakeKeyboard.KeyCode(char="A")) == "a"
    assert listener.normalize_key(FakeKeyboard.KeyCode(char="\x01")) == "a"
    assert listener.normalize_key(FakeKeyboard.KeyCode(char="\x02")) == "b"
    assert listener.normalize_key(FakeKeyboard.KeyCode(char="!")) is None
    assert listener.normalize_key(FakeKeyboard.KeyCode(vk=38)) is None
    assert listener.normalize_key(object()) is None

    listener.start()
    fake = FakeKeyboard.last_listener
    assert fake is not None
    fake.on_press(Key.ctrl)
    fake.on_press(Key.shift)
    fake.on_press(FakeKeyboard.KeyCode(char="A"))
    assert downs == ["start_listening"]
    fake.on_press(FakeKeyboard.KeyCode(char="A"))
    assert downs == ["start_listening"]
    fake.on_release(FakeKeyboard.KeyCode(char="A"))
    assert ups == ["start_listening"]

    # A control character still triggers when only Ctrl is held.
    fake.on_release(Key.shift)
    fake.on_release(Key.ctrl)
    fake.on_press(Key.ctrl)
    fake.on_press(FakeKeyboard.KeyCode(char="\x02"))
    assert downs == ["start_listening", "stop_listening"]
    fake.on_release(FakeKeyboard.KeyCode(char="\x02"))
    fake.on_release(Key.ctrl)
    assert ups[-1] == "stop_listening"


def test_pynput_action_listener_start_failure_is_wrapped() -> None:
    class BrokenKeyboard:
        class Key:
            alt_r = object()

        class Listener:
            def __init__(self, on_press, on_release):
                pass

            def start(self):
                raise OSError("X connection broken")

    listener = PynputActionHotkeyListener(
        default_shortcut_bindings(),
        on_action_down=lambda _action: None,
        on_action_up=lambda _action: None,
        keyboard_module=BrokenKeyboard,
    )
    with pytest.raises(HotkeyError) as excinfo:
        listener.start()
    assert "X connection broken" in str(excinfo.value)
    assert listener.running is False


def test_pynput_action_listener_no_shortcuts_is_noop() -> None:
    listener = PynputActionHotkeyListener(
        {action: None for action in default_shortcut_bindings()},
        on_action_down=lambda _action: None,
        on_action_up=lambda _action: None,
        keyboard_module=None,
    )
    listener.start()
    assert listener.running
    assert listener._listener is None
    listener.stop()
    assert not listener.running


# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------


def test_backend_name_selection_and_override() -> None:
    assert hotkey_backend_name({"XDG_SESSION_TYPE": "x11"}) == "pynput"
    assert hotkey_backend_name({"XDG_SESSION_TYPE": "wayland"}) == "evdev"
    assert (
        hotkey_backend_name(
            {"XDG_SESSION_TYPE": "wayland", "NE_ASR_HOTKEY_BACKEND": "pynput"}
        )
        == "pynput"
    )
    with pytest.raises(HotkeyError, match="Unsupported NE_ASR_HOTKEY_BACKEND"):
        hotkey_backend_name({"NE_ASR_HOTKEY_BACKEND": "magic"})


def test_create_action_listener_selects_by_session() -> None:
    downs, ups, on_down, on_up = _record_actions()
    listener = create_action_listener(
        default_shortcut_bindings(),
        on_action_down=on_down,
        on_action_up=on_up,
        env={"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"},
    )
    assert isinstance(listener, PynputActionHotkeyListener)

    listener = create_action_listener(
        default_shortcut_bindings(),
        on_action_down=on_down,
        on_action_up=on_up,
        env={"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"},
    )
    assert isinstance(listener, EvdevActionHotkeyListener)

    listener = create_action_listener(
        default_shortcut_bindings(),
        on_action_down=on_down,
        on_action_up=on_up,
        env={"XDG_SESSION_TYPE": "wayland", "NE_ASR_HOTKEY_BACKEND": "pynput"},
    )
    assert isinstance(listener, PynputActionHotkeyListener)

    with pytest.raises(HotkeyError):
        create_action_listener(
            default_shortcut_bindings(),
            on_action_down=on_down,
            on_action_up=on_up,
            env={"XDG_SESSION_TYPE": "x11", "NE_ASR_HOTKEY_BACKEND": "magic"},
        )
