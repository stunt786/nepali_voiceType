"""Wayland/global push-to-talk fallback: read /dev/input/event* via evdev.

Linux input devices are normally owned by ``root:input`` with mode 0660. To
use this backend the user must be in the ``input`` group::

    sudo usermod -aG input "$USER"    # then log out and back in
    id -nG | grep -w input            # verify

If an event device is not group-readable, install this udev rule and reload::

    # /etc/udev/rules.d/99-ne-asr-input.rules
    KERNEL=="event*", SUBSYSTEM=="input", GROUP="input", MODE="0660"

    sudo udevadm control --reload-rules && sudo udevadm trigger /dev/input

This reads keyboards directly, so it works in native Wayland apps (GNOME,
wlroots) and X11 alike. Only the configured key (Right Alt) is observed.
"""

from __future__ import annotations

import contextlib
import logging
import select
import threading
from typing import Any, Callable, Iterable

from ne_asr.config import HotkeyBinding
from ne_asr.hotkey.base import HotkeyError, HotkeyListener

LOGGER = logging.getLogger("ne_asr.hotkey.evdev")

UDEV_RULE_PATH = "/etc/udev/rules.d/99-ne-asr-input.rules"
UDEV_RULE = 'KERNEL=="event*", SUBSYSTEM=="input", GROUP="input", MODE="0660"'

EV_KEY = 1  # linux/input-event-codes.h; fallback if ecodes is unavailable
KEY_PRESS = 1
KEY_RELEASE = 0


def _load_evdev() -> Any:
    try:
        import evdev
    except ImportError as exc:
        raise HotkeyError(
            "evdev is not installed. Fix: python -m pip install evdev "
            "(or: python -m pip install -e '.[evdev]')"
        ) from exc
    return evdev


class EvdevHotkeyListener(HotkeyListener):
    """Background thread selecting readable keyboard event devices."""

    def __init__(
        self,
        binding: HotkeyBinding,
        on_press: Callable[[], None],
        on_release: Callable[[], None],
        *,
        device_paths: Iterable[str] | None = None,
        evdev_module: Any | None = None,
        poll_interval: float = 0.2,
    ) -> None:
        super().__init__(binding, on_press, on_release)
        self._device_paths = (
            list(device_paths) if device_paths is not None else None
        )
        self._evdev_module = evdev_module
        self._evdev: Any | None = None
        self._poll_interval = poll_interval
        self._devices: list[Any] = []
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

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
        detail = f" ({'; '.join(other_errors)})" if other_errors else ""
        return HotkeyError(
            f"No readable keyboard device supports {self.binding.evdev_name} "
            f"(code {self.binding.evdev_code}){detail}. Ensure a keyboard is "
            "connected and your user is in the 'input' group (id -nG). "
            "Alternative: add a GNOME custom shortcut for Right Alt that runs "
            "the injector (see docs/WAYLAND_NOTES.md)."
        )

    def start(self) -> None:
        if self._running:
            return
        evdev = self._evdev_module or _load_evdev()
        self._evdev = evdev
        ecodes = evdev.ecodes
        ev_key = getattr(ecodes, "EV_KEY", EV_KEY)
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
                capabilities = device.capabilities(absinfo=False)
                keys = capabilities.get(ev_key, [])
            except Exception as exc:  # noqa: BLE001
                other_errors.append(f"{path}: {exc}")
                with contextlib.suppress(Exception):
                    device.close()
                continue
            if self.binding.evdev_code in keys:
                devices.append(device)
            else:
                with contextlib.suppress(Exception):
                    device.close()

        if not devices:
            if permission_denied:
                raise self._permission_error(permission_denied)
            raise self._no_device_error(permission_denied, other_errors)

        self._devices = devices
        self._stop_event.clear()
        self._pressed = False
        self._thread = threading.Thread(
            target=self._run, name="ne-asr-evdev-hotkey", daemon=True
        )
        self._thread.start()
        self._running = True
        LOGGER.info(
            "evdev hotkey listener started on %d device(s) for %s",
            len(devices),
            self.binding.evdev_name,
        )

    def handle_event(self, type_: int, code: int, value: int) -> None:
        """Process one input event (separated from the thread loop for tests)."""
        ev_key = EV_KEY
        if self._evdev is not None:
            ev_key = getattr(getattr(self._evdev, "ecodes", None), "EV_KEY", EV_KEY)
        if type_ != ev_key or code != self.binding.evdev_code:
            return
        if value == KEY_PRESS:
            self._handle_down()
        elif value == KEY_RELEASE:
            self._handle_up()
        # value == 2 is auto-repeat; ignored because _handle_down dedupes anyway.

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
        self._running = False
        self._pressed = False
