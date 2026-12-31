"""Wayland injector: wl-copy/wl-paste clipboard + ydotool paste (uinput).

ydotool needs its daemon (``ydotoold``) running and access to ``/dev/uinput``.
On Ubuntu 26.04 the ``ydotool`` package ships version 1.0.4, whose ``key``
subcommand takes numeric Linux input codes (``KEY_LEFTCTRL=29``, ``KEY_V=47``),
so Ctrl+V is ``ydotool key 29:1 47:1 47:0 29:0``.

``wtype`` is supported as an alternative keystroke backend (or automatic
fallback when one is configured); it requires the compositor's
``zwp_virtual_keyboard_manager_v1`` protocol, which GNOME/Mutter does not
expose (wlroots compositors such as Sway/Hyprland do).

Focused-window class detection is not available to unprivileged Wayland
clients on GNOME, so terminals cannot be detected automatically. Users can set
``NE_ASR_WAYLAND_PASTE_COMBO=ctrl+shift+v`` to send the terminal paste
shortcut. See docs/WAYLAND_NOTES.md.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Mapping

from ne_asr.inject.base import Injector, run_command, tool_available

LOGGER = logging.getLogger("ne_asr.inject.wayland")

CLIPBOARD_TIMEOUT = 3.0
PASTE_TIMEOUT = 5.0
# Some desktop applications (notably office suites) fetch clipboard data
# asynchronously after receiving the paste shortcut. Keep the dictated text
# available long enough for those clients to finish the transfer.
CLIPBOARD_RESTORE_DELAY_S = 1.0

# Linux input-event-codes.h values used by ydotool 1.0.x key syntax.
KEY_LEFTCTRL = 29
KEY_LEFTSHIFT = 42
KEY_V = 47

PASTE_COMBOS: dict[str, tuple[str, ...]] = {
    "ctrl+v": (
        f"{KEY_LEFTCTRL}:1",
        f"{KEY_V}:1",
        f"{KEY_V}:0",
        f"{KEY_LEFTCTRL}:0",
    ),
    "ctrl+shift+v": (
        f"{KEY_LEFTCTRL}:1",
        f"{KEY_LEFTSHIFT}:1",
        f"{KEY_V}:1",
        f"{KEY_V}:0",
        f"{KEY_LEFTSHIFT}:0",
        f"{KEY_LEFTCTRL}:0",
    ),
}
DEFAULT_PASTE_COMBO = "ctrl+v"


def ydotool_socket_path(env: Mapping[str, str] | None = None) -> Path:
    """Where ydotoold listens by default (``$YDOTOOL_SOCKET`` or runtime dir)."""
    env = os.environ if env is None else env
    override = (env.get("YDOTOOL_SOCKET") or "").strip()
    if override:
        return Path(override)
    runtime = (env.get("XDG_RUNTIME_DIR") or "").strip()
    if runtime:
        return Path(runtime) / ".ydotool_socket"
    return Path("/tmp/.ydotool_socket")


class LinuxWaylandInjector(Injector):
    """Clipboard-paste injector for Wayland sessions (GNOME et al.)."""

    name = "linux_wayland"

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        keystroke_tool: str | None = None,
        fallback_tool: str | None = None,
        clipboard_tool: str = "wl-copy",
    ) -> None:
        self._env = os.environ if env is None else env
        self._sleep = sleep
        self._clipboard = clipboard_tool

        if keystroke_tool is None:
            if tool_available("ydotool"):
                keystroke_tool = "ydotool"
            elif tool_available("wtype"):
                keystroke_tool = "wtype"
            else:
                keystroke_tool = "ydotool"
        if keystroke_tool not in ("ydotool", "wtype"):
            raise ValueError("keystroke_tool must be 'ydotool' or 'wtype'")
        self._keystroke_tool = keystroke_tool

        if fallback_tool is None:
            fallback_tool = (
                "wtype"
                if keystroke_tool == "ydotool" and tool_available("wtype")
                else None
            )
        if fallback_tool not in (None, "wtype"):
            raise ValueError("fallback_tool must be None or 'wtype'")
        self._fallback_tool = fallback_tool

        raw_combo = (
            self._env.get("NE_ASR_WAYLAND_PASTE_COMBO") or DEFAULT_PASTE_COMBO
        ).strip().lower()
        if raw_combo not in PASTE_COMBOS:
            LOGGER.warning(
                "Unsupported NE_ASR_WAYLAND_PASTE_COMBO=%r; using %r",
                raw_combo,
                DEFAULT_PASTE_COMBO,
            )
            raw_combo = DEFAULT_PASTE_COMBO
        self._paste_combo = raw_combo

    # -- preflight ---------------------------------------------------------

    def is_available(self) -> tuple[bool, str]:
        problems: list[str] = []
        if not (tool_available("wl-copy") and tool_available("wl-paste")):
            problems.append("wl-clipboard (wl-copy/wl-paste)")
        if self._keystroke_tool == "ydotool":
            if not tool_available("ydotool"):
                problems.append("ydotool")
            else:
                socket = ydotool_socket_path(self._env)
                if not socket.exists():
                    return (
                        False,
                        f"ydotoold socket not found at {socket}. Start the daemon "
                        "with: systemctl --user enable --now ydotool.service "
                        "(needs membership in the 'input' group for /dev/uinput; "
                        "see docs/WAYLAND_NOTES.md).",
                    )
        elif not tool_available("wtype"):
            problems.append("wtype")
        if problems:
            return (
                False,
                "Wayland injection needs "
                + ", ".join(problems)
                + ". Fix: sudo apt install -y wl-clipboard ydotool "
                "(ydotool requires ydotoold + /dev/uinput access; see "
                "docs/WAYLAND_NOTES.md).",
            )
        return True, ""

    # -- clipboard ------------------------------------------------

    def _read_clipboard(self) -> str:
        try:
            result = run_command(
                ["wl-paste", "--no-newline"], timeout=CLIPBOARD_TIMEOUT
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.warning("Could not read Wayland clipboard: %s", exc)
            return ""
        if result.returncode != 0:
            LOGGER.debug(
                "wl-paste returned %s: %s",
                result.returncode,
                (result.stderr or "").strip(),
            )
            return ""
        return result.stdout or ""

    def _write_clipboard(self, text: str) -> bool:
        try:
            # capture=False: wl-copy forks a clipboard owner that inherits
            # stdio; pipe capture would hang until the timeout.
            result = run_command(
                [self._clipboard],
                input_text=text,
                timeout=CLIPBOARD_TIMEOUT,
                capture=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.error(
                "Could not set clipboard with %s: %s. Fix: sudo apt install -y wl-clipboard",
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

    # -- keystroke backends ------------------------------------------------

    def _ydotool_paste(self) -> bool:
        combo = PASTE_COMBOS[self._paste_combo]
        argv = ["ydotool", "key", *combo]
        try:
            result = run_command(argv, timeout=PASTE_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.error(
                "ydotool key failed: %s. Fix: sudo apt install -y ydotool; "
                "systemctl --user enable --now ydotool.service",
                exc,
            )
            return False
        if result.returncode != 0:
            LOGGER.warning(
                "ydotool key failed (rc=%s): %s",
                result.returncode,
                (result.stderr or "").strip(),
            )
            return False
        return True

    def _wtype_type(self, text: str) -> bool:
        timeout = max(10.0, 5.0 + 0.05 * len(text))
        try:
            result = run_command(["wtype", "--", text], timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.error(
                "wtype failed: %s. Fix: sudo apt install -y wtype (wlroots only)",
                exc,
            )
            return False
        if result.returncode != 0:
            LOGGER.error(
                "wtype failed (rc=%s): %s",
                result.returncode,
                (result.stderr or "").strip(),
            )
            return False
        return True

    # -- public API --------------------------------------------------------

    def inject(self, text: str) -> bool:
        if not text:
            return True

        if self._keystroke_tool == "wtype":
            return self._wtype_type(text)

        saved = self._read_clipboard()
        if not self._write_clipboard(text):
            if self._fallback_tool == "wtype":
                LOGGER.warning("wl-copy failed; falling back to wtype")
                return self._wtype_type(text)
            return False

        ok = False
        try:
            ok = self._ydotool_paste()
            if not ok and self._fallback_tool == "wtype":
                LOGGER.warning("ydotool paste failed; falling back to wtype")
                ok = self._wtype_type(text)
        finally:
            self._sleep(CLIPBOARD_RESTORE_DELAY_S)
            if not self._write_clipboard(saved):
                LOGGER.warning("Could not restore previous clipboard contents")
        return ok
