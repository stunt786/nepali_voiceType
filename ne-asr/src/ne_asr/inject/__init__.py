"""Linux injection backends and session-based selection."""

from __future__ import annotations

import logging
import os
from typing import Mapping

from ne_asr.inject.base import (
    Injector,
    InjectorUnavailable,
    run_command,
    tool_available,
)
from ne_asr.inject.linux_detect import (
    SessionInfo,
    detect_session,
    warn_if_wayland_tools_missing,
    wayland_tools_status,
)
from ne_asr.inject.linux_wayland import LinuxWaylandInjector
from ne_asr.inject.linux_x11 import LinuxX11Injector

__all__ = [
    "Injector",
    "InjectorUnavailable",
    "LinuxWaylandInjector",
    "LinuxX11Injector",
    "SessionInfo",
    "create_injector",
    "detect_session",
    "run_command",
    "tool_available",
    "warn_if_wayland_tools_missing",
    "wayland_tools_status",
]


def create_injector(
    env: Mapping[str, str] | None = None,
    logger: logging.Logger | None = None,
) -> Injector:
    """Pick the injector backend for the current session.

    ``XDG_SESSION_TYPE=wayland`` -> :class:`LinuxWaylandInjector` (with a
    warning if required tools are missing); ``x11`` -> :class:`LinuxX11Injector`.
    """
    env = os.environ if env is None else env
    log = logger or logging.getLogger("ne_asr.inject")
    session = detect_session(env)
    if session.session_type == "wayland":
        warn_if_wayland_tools_missing(env=env, logger=log)
        return LinuxWaylandInjector(env=env)
    if session.session_type == "x11":
        return LinuxX11Injector(env=env)
    raise InjectorUnavailable(
        "Cannot detect a graphical session (XDG_SESSION_TYPE, DISPLAY and "
        "WAYLAND_DISPLAY are unset). Run inside a desktop session, or use "
        "scripts/manual_inject_test.sh after logging into the desktop."
    )
