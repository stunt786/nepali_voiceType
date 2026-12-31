"""Push-to-talk hotkey listener interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable

from ne_asr.config import HotkeyBinding


class HotkeyError(RuntimeError):
    """Hotkey listener could not start, with an actionable explanation."""


class HotkeyListener(ABC):
    """Calls ``on_press`` on key-down and ``on_release`` on key-up once each."""

    def __init__(
        self,
        binding: HotkeyBinding,
        on_press: Callable[[], None],
        on_release: Callable[[], None],
    ) -> None:
        self.binding = binding
        self._on_press = on_press
        self._on_release = on_release
        self._pressed = False
        self._running = False

    @property
    def pressed(self) -> bool:
        return self._pressed

    @property
    def running(self) -> bool:
        return self._running

    def _handle_down(self) -> None:
        # Deduplicate key auto-repeat: only the first key-down starts capture.
        if self._pressed:
            return
        self._pressed = True
        self._on_press()

    def _handle_up(self) -> None:
        if not self._pressed:
            return
        self._pressed = False
        self._on_release()

    @abstractmethod
    def start(self) -> None:
        """Begin listening (non-blocking)."""

    @abstractmethod
    def stop(self) -> None:
        """Stop listening and release resources; safe to call twice."""
