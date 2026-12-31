"""X11 global push-to-talk hotkey via pynput.

pynput uses X11 (XRecord/XTest), so this backend only sees key events while
the X server has focus. That works for X11 sessions and XWayland apps, but not
for native Wayland clients; Wayland uses :mod:`ne_asr.hotkey.linux_evdev`.
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any, Callable

from ne_asr.config import HotkeyBinding
from ne_asr.hotkey.base import HotkeyError, HotkeyListener

LOGGER = logging.getLogger("ne_asr.hotkey.pynput")


class PynputHotkeyListener(HotkeyListener):
    def __init__(
        self,
        binding: HotkeyBinding,
        on_press: Callable[[], None],
        on_release: Callable[[], None],
        *,
        keyboard_module: Any | None = None,
    ) -> None:
        super().__init__(binding, on_press, on_release)
        self._keyboard_module = keyboard_module
        self._listener: Any | None = None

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
        except Exception as exc:  # noqa: BLE001 - e.g. no X display available
            raise HotkeyError(
                f"pynput could not initialise its X11 backend ({exc}). "
                "Make sure DISPLAY points at a running X server; on Wayland use "
                "the evdev backend instead (NE_ASR_HOTKEY_BACKEND=evdev)."
            ) from exc
        return keyboard

    def start(self) -> None:
        if self._running:
            return
        keyboard = self._load_keyboard()
        try:
            target = getattr(keyboard.Key, self.binding.pynput_key)
        except AttributeError as exc:
            raise HotkeyError(
                f"pynput has no key named {self.binding.pynput_key!r} for hotkey "
                f"{self.binding.name!r}."
            ) from exc

        def on_pynput_press(key: Any) -> None:
            if key == target:
                self._handle_down()

        def on_pynput_release(key: Any) -> None:
            if key == target:
                self._handle_up()

        try:
            listener = keyboard.Listener(
                on_press=on_pynput_press, on_release=on_pynput_release
            )
            listener.start()
        except Exception as exc:  # noqa: BLE001
            raise HotkeyError(
                f"Could not start the pynput hotkey listener: {exc}. "
                "Check DISPLAY and the X11 session."
            ) from exc
        self._listener = listener
        self._running = True
        LOGGER.info("pynput hotkey listener started for %s", self.binding.name)

    def stop(self) -> None:
        listener, self._listener = self._listener, None
        self._running = False
        self._pressed = False
        if listener is not None:
            with contextlib.suppress(Exception):
                listener.stop()
