"""Multi-operation global shortcut listeners (push-to-talk, toggle, start/stop).

The existing :class:`~ne_asr.hotkey.base.HotkeyListener` handles one
press-and-hold key. The desktop UI and updated CLI injector need several
shortcuts, including chords such as ``ctrl+alt+space``. This module provides
an action listener that tracks all configured keys and reports action
press/release edges:

- :class:`EvdevActionHotkeyListener` reads ``/dev/input/event*`` (Wayland).
- :class:`PynputActionHotkeyListener` uses pynput's X11 listener.
- :func:`create_action_listener` selects the backend for the session.
"""

from __future__ import annotations

import contextlib
import logging
import os
import select
import threading
from typing import Any, Callable, Hashable, Iterable, Mapping

from ne_asr.hotkey.base import HotkeyError
from ne_asr.hotkey.linux_evdev import UDEV_RULE, UDEV_RULE_PATH, _load_evdev
from ne_asr.inject.linux_detect import detect_session
from ne_asr.shortcuts import (
    PYNPUT_CHAR_TO_CANONICAL,
    PYNPUT_KEY_TO_CANONICAL,
    Shortcut,
)

LOGGER = logging.getLogger("ne_asr.hotkey.actions")

ActionCallback = Callable[[str], None]
ShortcutMap = Mapping[str, Shortcut | None]


def _assigned(shortcuts: ShortcutMap) -> dict[str, Shortcut]:
    return {
        action: shortcut
        for action, shortcut in shortcuts.items()
        if shortcut is not None
    }


class ChordTracker:
    """Translate pressed/released keys into shortcut action edges.

    Keys are opaque hashables (evdev key codes for the evdev backend,
    canonical key names for pynput). A binding becomes active when every key
    in its set is pressed, and releases as soon as any required key is
    released. Auto-repeat key-down events are naturally deduplicated because
    an active binding is not re-triggered until it is released.
    """

    def __init__(self, bindings: Mapping[str, Iterable[Hashable]]) -> None:
        self._required: dict[str, frozenset[Hashable]] = {
            action: frozenset(keys) for action, keys in bindings.items() if keys
        }
        self._pressed: set[Hashable] = set()
        self._active: set[str] = set()

    @property
    def active_actions(self) -> frozenset[str]:
        return frozenset(self._active)

    def press(self, key: Hashable) -> list[str]:
        self._pressed.add(key)
        triggered: list[str] = []
        for action, required in self._required.items():
            if action not in self._active and required <= self._pressed:
                self._active.add(action)
                triggered.append(action)
        return triggered

    def release(self, key: Hashable) -> list[str]:
        self._pressed.discard(key)
        released: list[str] = []
        for action, required in self._required.items():
            if action in self._active and not required <= self._pressed:
                self._active.discard(action)
                released.append(action)
        return released

    def reset(self) -> None:
        self._pressed.clear()
        self._active.clear()


class ActionHotkeyListener:
    """Common lifecycle/callback wrapper for action shortcut listeners."""

    name = "actions"

    def __init__(
        self,
        shortcuts: ShortcutMap,
        *,
        on_action_down: ActionCallback,
        on_action_up: ActionCallback,
    ) -> None:
        self.shortcuts: dict[str, Shortcut] = _assigned(shortcuts)
        self._on_action_down = on_action_down
        self._on_action_up = on_action_up
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    def _notify_down(self, action: str) -> None:
        try:
            self._on_action_down(action)
        except Exception:  # noqa: BLE001 - never kill a listener thread
            LOGGER.exception("Shortcut down callback failed for %s", action)

    def _notify_up(self, action: str) -> None:
        try:
            self._on_action_up(action)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Shortcut up callback failed for %s", action)

    def start(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    def stop(self) -> None:  # pragma: no cover - abstract
        raise NotImplementedError


class EvdevActionHotkeyListener(ActionHotkeyListener):
    """Read Linux input event devices for all configured shortcuts."""

    name = "evdev"

    def __init__(
        self,
        shortcuts: ShortcutMap,
        *,
        on_action_down: ActionCallback,
        on_action_up: ActionCallback,
        device_paths: Iterable[str] | None = None,
        evdev_module: Any | None = None,
        poll_interval: float = 0.2,
    ) -> None:
        super().__init__(
            shortcuts,
            on_action_down=on_action_down,
            on_action_up=on_action_up,
        )
        self._device_paths = (
            list(device_paths) if device_paths is not None else None
        )
        self._evdev_module = evdev_module
        self._evdev: Any | None = None
        self._poll_interval = poll_interval
        self._devices: list[Any] = []
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._tracker = ChordTracker(
            {
                action: shortcut.evdev_codes
                for action, shortcut in self.shortcuts.items()
            }
        )

    def _permission_error(self, paths: list[str]) -> HotkeyError:
        return HotkeyError(
            "Permission denied reading keyboard device(s): "
            + ", ".join(paths)
            + '. Fix: sudo usermod -aG input "$USER", then log out and back in '
            "(verify with: id -nG | grep -w input). If devices are still not "
            f"group-readable, add {UDEV_RULE_PATH} containing: {UDEV_RULE} "
            "then run: sudo udevadm control --reload-rules && sudo udevadm trigger /dev/input"
        )

    def _no_device_error(
        self, permission_denied: list[str], other_errors: list[str]
    ) -> HotkeyError:
        labels = ", ".join(shortcut.label for shortcut in self.shortcuts.values())
        detail = f" ({'; '.join(other_errors)})" if other_errors else ""
        return HotkeyError(
            f"No readable keyboard device supports the configured shortcuts "
            f"({labels}){detail}. Ensure a keyboard is connected and your user "
            "is in the 'input' group (id -nG). Alternative: add GNOME custom "
            "shortcuts (see docs/WAYLAND_NOTES.md)."
        )

    def _supports_any_shortcut(self, keys: Iterable[int]) -> bool:
        key_set = set(keys)
        return any(
            set(shortcut.evdev_codes) <= key_set
            for shortcut in self.shortcuts.values()
        )

    def start(self) -> None:
        if self._running:
            return
        if not self.shortcuts:
            # Nothing assigned: run as a no-op listener so the UI can still
            # use Start/Stop buttons without failing on missing devices.
            self._running = True
            return

        evdev = self._evdev_module or _load_evdev()
        self._evdev = evdev
        ecodes = evdev.ecodes
        ev_key = getattr(ecodes, "EV_KEY", 1)
        paths = (
            self._device_paths
            if self._device_paths is not None
            else list(evdev.list_devices())
        )

        devices: list[Any] = []
        permission_denied: list[str] = []
        other_errors: list[str] = []
        for path in paths:
            try:
                device = evdev.InputDevice(path)
            except PermissionError:
                permission_denied.append(str(path))
                continue
            except OSError as exc:
                other_errors.append(f"{path}: {exc}")
                continue
            try:
                keys = device.capabilities(absinfo=False).get(ev_key, [])
            except Exception as exc:  # noqa: BLE001
                other_errors.append(f"{path}: {exc}")
                with contextlib.suppress(Exception):
                    device.close()
                continue
            if self._supports_any_shortcut(keys):
                devices.append(device)
            else:
                with contextlib.suppress(Exception):
                    device.close()

        if not devices:
            if permission_denied:
                raise self._permission_error(permission_denied)
            raise self._no_device_error(permission_denied, other_errors)

        self._devices = devices
        self._tracker.reset()
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="ne-asr-evdev-shortcuts", daemon=True
        )
        self._thread.start()
        self._running = True
        LOGGER.info(
            "evdev shortcut listener started on %d device(s) for %s",
            len(devices),
            ", ".join(
                f"{action}={shortcut.text}"
                for action, shortcut in self.shortcuts.items()
            ),
        )

    def handle_event(self, type_: int, code: int, value: int) -> None:
        ev_key = 1
        if self._evdev is not None:
            ev_key = getattr(
                getattr(self._evdev, "ecodes", None), "EV_KEY", 1
            )
        if type_ != ev_key:
            return
        if value == 1:
            for action in self._tracker.press(code):
                self._notify_down(action)
        elif value == 0:
            for action in self._tracker.release(code):
                self._notify_up(action)
        # value == 2 is auto-repeat; the tracker already ignores repeats.

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                ready, _, _ = select.select(
                    self._devices, [], [], self._poll_interval
                )
            except (OSError, ValueError) as exc:
                if not self._stop_event.is_set():
                    LOGGER.error("evdev select failed: %s", exc)
                break
            for device in ready:
                try:
                    events = device.read()
                except BlockingIOError:
                    continue
                except OSError as exc:
                    LOGGER.warning(
                        "evdev read failed on %s: %s",
                        getattr(device, "path", device),
                        exc,
                    )
                    continue
                for event in events:
                    self.handle_event(event.type, event.code, event.value)

    def stop(self) -> None:
        self._stop_event.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
        for device in self._devices:
            with contextlib.suppress(Exception):
                device.close()
        self._devices = []
        self._tracker.reset()
        self._running = False


class PynputActionHotkeyListener(ActionHotkeyListener):
    """X11 multi-operation listener using pynput key press/release events."""

    name = "pynput"

    def __init__(
        self,
        shortcuts: ShortcutMap,
        *,
        on_action_down: ActionCallback,
        on_action_up: ActionCallback,
        keyboard_module: Any | None = None,
    ) -> None:
        super().__init__(
            shortcuts,
            on_action_down=on_action_down,
            on_action_up=on_action_up,
        )
        self._keyboard_module = keyboard_module
        self._listener: Any | None = None
        self._key_lookup: dict[Any, str] = {}
        self._tracker = ChordTracker(
            {
                action: shortcut.keys
                for action, shortcut in self.shortcuts.items()
            }
        )

    def _build_key_lookup(self, keyboard: Any) -> None:
        lookup: dict[Any, str] = {}
        key_enum = getattr(keyboard, "Key", None)
        if key_enum is not None:
            for attr, canonical in PYNPUT_KEY_TO_CANONICAL.items():
                if hasattr(key_enum, attr):
                    lookup[getattr(key_enum, attr)] = canonical
        self._key_lookup = lookup

    def normalize_key(self, key: Any) -> str | None:
        """Map a pynput Key/KeyCode to a canonical key name (or None)."""
        try:
            canonical = self._key_lookup.get(key)
        except TypeError:
            canonical = None
        if canonical is not None:
            return canonical
        char = getattr(key, "char", None)
        if isinstance(char, str) and len(char) == 1:
            # Some X11 setups report Ctrl+letter as the corresponding ASCII
            # control character (Ctrl+A -> "\x01") instead of the letter.
            if "\x01" <= char <= "\x1a":
                return chr(ord("a") + ord(char) - 1)
            return PYNPUT_CHAR_TO_CANONICAL.get(char.lower())
        return None

    def _load_keyboard(self) -> Any:
        if self._keyboard_module is not None:
            return self._keyboard_module
        try:
            from pynput import keyboard
        except ImportError as exc:
            raise HotkeyError(
                "pynput is not installed. Fix: python -m pip install pynput "
                "(or: python -m pip install -e '.[x11]')"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - e.g. no X display
            raise HotkeyError(
                f"pynput could not initialise its X11 backend ({exc}). "
                "Make sure DISPLAY points at a running X server; on Wayland use "
                "the evdev backend instead (NE_ASR_HOTKEY_BACKEND=evdev)."
            ) from exc
        return keyboard

    def _on_press(self, key: Any) -> None:
        canonical = self.normalize_key(key)
        if canonical is None:
            return
        for action in self._tracker.press(canonical):
            self._notify_down(action)

    def _on_release(self, key: Any) -> None:
        canonical = self.normalize_key(key)
        if canonical is None:
            return
        for action in self._tracker.release(canonical):
            self._notify_up(action)

    def start(self) -> None:
        if self._running:
            return
        if not self.shortcuts:
            self._running = True
            return
        keyboard = self._load_keyboard()
        self._build_key_lookup(keyboard)
        listener: Any = None
        try:
            listener = keyboard.Listener(
                on_press=self._on_press, on_release=self._on_release
            )
            listener.start()
        except Exception as exc:  # noqa: BLE001
            if listener is not None:
                with contextlib.suppress(Exception):
                    listener.stop()
            raise HotkeyError(
                f"Could not start the pynput shortcut listener: {exc}. "
                "Check DISPLAY and the X11 session."
            ) from exc
        self._tracker.reset()
        self._listener = listener
        self._running = True
        LOGGER.info(
            "pynput shortcut listener started for %s",
            ", ".join(
                f"{action}={shortcut.text}"
                for action, shortcut in self.shortcuts.items()
            ),
        )

    def stop(self) -> None:
        listener, self._listener = self._listener, None
        self._running = False
        self._tracker.reset()
        if listener is not None:
            with contextlib.suppress(Exception):
                listener.stop()


def hotkey_backend_name(env: Mapping[str, str] | None = None) -> str:
    """Return the selected shortcut backend ('pynput' or 'evdev')."""
    env_map = os.environ if env is None else env
    override = (env_map.get("NE_ASR_HOTKEY_BACKEND") or "").strip().lower()
    if override:
        if override not in ("pynput", "evdev"):
            raise HotkeyError(
                f"Unsupported NE_ASR_HOTKEY_BACKEND={override!r}. Use 'pynput' or 'evdev'."
            )
        return override
    session = detect_session(env_map)
    return "pynput" if session.session_type == "x11" else "evdev"


def create_action_listener(
    shortcuts: ShortcutMap,
    *,
    on_action_down: ActionCallback,
    on_action_up: ActionCallback,
    env: Mapping[str, str] | None = None,
    logger: logging.Logger | None = None,
) -> ActionHotkeyListener:
    """Create the multi-shortcut listener appropriate for this session."""
    log = logger or logging.getLogger("ne_asr.hotkey")
    backend = hotkey_backend_name(env)
    assigned = _assigned(shortcuts)
    summary = ", ".join(
        f"{action}={shortcut.text}" for action, shortcut in assigned.items()
    ) or "no shortcuts assigned"
    if backend == "pynput":
        log.info("Shortcut backend: pynput (X11) for %s", summary)
        return PynputActionHotkeyListener(
            shortcuts,
            on_action_down=on_action_down,
            on_action_up=on_action_up,
        )
    session = detect_session(env)
    log.info(
        "Shortcut backend: evdev (%s) for %s; requires membership in the 'input' group",
        session.session_type,
        summary,
    )
    return EvdevActionHotkeyListener(
        shortcuts,
        on_action_down=on_action_down,
        on_action_up=on_action_up,
    )


__all__ = [
    "ActionHotkeyListener",
    "ChordTracker",
    "EvdevActionHotkeyListener",
    "PynputActionHotkeyListener",
    "create_action_listener",
    "hotkey_backend_name",
]
