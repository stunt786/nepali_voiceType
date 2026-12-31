"""Linux session detection (X11 vs Wayland) for injector backend selection."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Mapping

from ne_asr.inject.base import tool_available


@dataclass(frozen=True)
class SessionInfo:
    session_type: str  # "x11" | "wayland" | "unknown"
    wayland_display: str | None = None
    display: str | None = None
    desktop: str | None = None


def detect_session(env: Mapping[str, str] | None = None) -> SessionInfo:
    """Detect the graphical session from ``XDG_SESSION_TYPE``/``WAYLAND_DISPLAY``."""
    env = os.environ if env is None else env
    raw_type = (env.get("XDG_SESSION_TYPE") or "").strip().lower()
    wayland_display = (env.get("WAYLAND_DISPLAY") or "").strip() or None
    display = (env.get("DISPLAY") or "").strip() or None
    desktop = (env.get("XDG_CURRENT_DESKTOP") or "").strip() or None

    if raw_type == "wayland" or (not raw_type and wayland_display):
        session_type = "wayland"
    elif raw_type == "x11" or (not raw_type and display):
        session_type = "x11"
    else:
        session_type = "unknown"

    return SessionInfo(
        session_type=session_type,
        wayland_display=wayland_display,
        display=display,
        desktop=desktop,
    )


def wayland_tools_status() -> dict[str, bool]:
    """Availability of the tools the Wayland backend needs."""
    return {
        "wl_copy": tool_available("wl-copy"),
        "wl_paste": tool_available("wl-paste"),
        "ydotool": tool_available("ydotool"),
        "wtype": tool_available("wtype"),
    }


def warn_if_wayland_tools_missing(
    env: Mapping[str, str] | None = None,
    logger: logging.Logger | None = None,
) -> list[str]:
    """Log actionable warnings for missing Wayland tools; return the warnings."""
    log = logger or logging.getLogger("ne_asr.inject")
    tools = wayland_tools_status()
    warnings: list[str] = []

    if not (tools["wl_copy"] and tools["wl_paste"]):
        message = (
            "Wayland clipboard tools are missing (wl-copy/wl-paste). "
            "Fix: sudo apt install -y wl-clipboard"
        )
        log.warning(message)
        warnings.append(message)

    if not (tools["ydotool"] or tools["wtype"]):
        message = (
            "Wayland keystroke injection needs ydotool (recommended) or wtype. "
            "Fix: sudo apt install -y ydotool, add your user to the input group "
            "(sudo usermod -aG input \"$USER\", then log out/in), and run "
            "systemctl --user enable --now ydotool.service. "
            "wtype (sudo apt install -y wtype) only works on wlroots compositors, "
            "not GNOME. See docs/WAYLAND_NOTES.md."
        )
        log.warning(message)
        warnings.append(message)

    return warnings
