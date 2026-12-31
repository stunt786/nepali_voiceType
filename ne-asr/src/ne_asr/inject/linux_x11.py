"""X11 injector: xclip/xsel clipboard save/restore + xdotool paste/type.

Flow for :meth:`LinuxX11Injector.inject`:

1. Read the current clipboard (``xclip -selection clipboard -o``).
2. Put the transcript on the clipboard (``xclip -selection clipboard -i``).
3. Ask xdotool for the focused window class; terminals get ``ctrl+shift+v``
   instead of ``ctrl+v``.
4. Send the paste shortcut (``xdotool key --clearmodifiers <shortcut>``); if
   that fails, fall back to ``xdotool type --clearmodifiers --delay 12 -- <text>``.
5. Wait one second, then restore the previous clipboard contents.

Setting ``NE_ASR_X11_FORCE_TYPE=1`` skips the clipboard entirely and types the
text (useful for apps where paste is blocked).
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from typing import Callable, Mapping

from ne_asr.config import TERMINAL_WINDOW_CLASSES
from ne_asr.inject.base import Injector, run_command, tool_available

LOGGER = logging.getLogger("ne_asr.inject.x11")

CLIPBOARD_TIMEOUT = 3.0
PASTE_TIMEOUT = 5.0
WINDOW_CLASS_TIMEOUT = 1.5
CLIPBOARD_RESTORE_DELAY_S = 1.0


def is_terminal_class(window_class: str | None) -> bool:
    """True for common terminal window classes (case-insensitive, best effort)."""
    if not window_class:
        return False
    normalized = window_class.strip().lower()
    return any(token in normalized for token in TERMINAL_WINDOW_CLASSES)


class LinuxX11Injector(Injector):
    """Clipboard-paste injector for X11 sessions."""

    name = "linux_x11"

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        clipboard_tool: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._env = os.environ if env is None else env
        if clipboard_tool is not None:
            if clipboard_tool not in ("xclip", "xsel"):
                raise ValueError("clipboard_tool must be 'xclip' or 'xsel'")
            self._clipboard = clipboard_tool
        elif tool_available("xclip") or not tool_available("xsel"):
            self._clipboard = "xclip"
        else:
            self._clipboard = "xsel"
        self._sleep = sleep

    # -- preflight ---------------------------------------------------------

    def is_available(self) -> tuple[bool, str]:
        missing: list[str] = []
        if not tool_available("xdotool"):
            missing.append("xdotool")
        if not (
            tool_available(self._clipboard)
            or tool_available("xclip")
            or tool_available("xsel")
        ):
            missing.append("xclip (or xsel)")
        if missing:
            return (
                False,
                "X11 injection needs "
                + ", ".join(missing)
                + ". Fix: sudo apt install -y xdotool xclip xsel",
            )
        return True, ""

    # -- clipboard helpers -------------------------------------------------

    def _clipboard_read_argv(self) -> list[str]:
        if self._clipboard == "xclip":
            return ["xclip", "-selection", "clipboard", "-o"]
        return ["xsel", "--clipboard", "--output"]

    def _clipboard_write_argv(self) -> list[str]:
        if self._clipboard == "xclip":
            return ["xclip", "-selection", "clipboard", "-i"]
        return ["xsel", "--clipboard", "--input"]

    def _read_clipboard(self) -> str:
        try:
            result = run_command(
                self._clipboard_read_argv(), timeout=CLIPBOARD_TIMEOUT
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.warning("Could not read clipboard with %s: %s", self._clipboard, exc)
            return ""
        if result.returncode != 0:
            # Empty clipboard is normal (xclip exits non-zero if no owner).
            LOGGER.debug(
                "Clipboard read with %s returned %s: %s",
                self._clipboard,
                result.returncode,
                (result.stderr or "").strip(),
            )
            return ""
        return result.stdout or ""

    def _write_clipboard(self, text: str) -> bool:
        try:
            result = run_command(
                self._clipboard_write_argv(),
                input_text=text,
                timeout=CLIPBOARD_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.error(
                "Could not set clipboard with %s: %s. Fix: sudo apt install -y xclip xsel",
                self._clipboard,
                exc,
            )
            return False
        if result.returncode != 0:
            LOGGER.error(
                "Could not set clipboard with %s (rc=%s): %s",
                self._clipboard,
                result.returncode,
                (result.stderr or "").strip(),
            )
            return False
        return True

    # -- focused window / paste / type ------------------------------------

    def _focused_window_class(self) -> str | None:
        try:
            result = run_command(
                ["xdotool", "getactivewindow", "getwindowclassname"],
                timeout=WINDOW_CLASS_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        value = (result.stdout or "").strip()
        return value or None

    def _paste(self, shortcut: str) -> bool:
        try:
            result = run_command(
                ["xdotool", "key", "--clearmodifiers", shortcut],
                timeout=PASTE_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.error(
                "xdotool key failed: %s. Fix: sudo apt install -y xdotool", exc
            )
            return False
        if result.returncode != 0:
            LOGGER.warning(
                "xdotool key %s failed (rc=%s): %s",
                shortcut,
                result.returncode,
                (result.stderr or "").strip(),
            )
            return False
        return True

    def _type_text(self, text: str) -> bool:
        timeout = max(10.0, 5.0 + 0.05 * len(text))
        try:
            result = run_command(
                [
                    "xdotool",
                    "type",
                    "--clearmodifiers",
                    "--delay",
                    "12",
                    "--",
                    text,
                ],
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.error(
                "xdotool type failed: %s. Fix: sudo apt install -y xdotool", exc
            )
            return False
        if result.returncode != 0:
            LOGGER.error(
                "xdotool type failed (rc=%s): %s",
                result.returncode,
                (result.stderr or "").strip(),
            )
            return False
        return True

    # -- public API --------------------------------------------------------

    def inject(self, text: str) -> bool:
        if not text:
            return True

        force_type = (self._env.get("NE_ASR_X11_FORCE_TYPE") or "").strip().lower()
        if force_type in {"1", "true", "yes", "on"}:
            return self._type_text(text)

        saved = self._read_clipboard()
        if not self._write_clipboard(text):
            LOGGER.warning("Clipboard unavailable; falling back to xdotool type")
            return self._type_text(text)

        ok = False
        try:
            window_class = self._focused_window_class()
            shortcut = "ctrl+shift+v" if is_terminal_class(window_class) else "ctrl+v"
            ok = self._paste(shortcut)
            if not ok:
                LOGGER.warning("Paste failed; falling back to xdotool type")
                ok = self._type_text(text)
        finally:
            self._sleep(CLIPBOARD_RESTORE_DELAY_S)
            if not self._write_clipboard(saved):
                LOGGER.warning("Could not restore previous clipboard contents")
        return ok
