"""Global push-to-talk hotkey backends and selection."""

from __future__ import annotations

import logging
import os
from typing import Callable, Mapping

from ne_asr.config import HotkeyBinding, hotkey_binding
from ne_asr.hotkey.actions import (
    ActionHotkeyListener,
    ChordTracker,
    EvdevActionHotkeyListener,
    PynputActionHotkeyListener,
    create_action_listener,
    hotkey_backend_name,
)
from ne_asr.hotkey.base import HotkeyError, HotkeyListener
from ne_asr.hotkey.linux_evdev import UDEV_RULE, UDEV_RULE_PATH, EvdevHotkeyListener
from ne_asr.hotkey.linux_pynput import PynputHotkeyListener
from ne_asr.inject.linux_detect import detect_session

__all__ = [
    "ActionHotkeyListener",
    "ChordTracker",
    "EvdevActionHotkeyListener",
    "EvdevHotkeyListener",
    "HotkeyBinding",
    "HotkeyError",
    "HotkeyListener",
    "PynputActionHotkeyListener",
    "PynputHotkeyListener",
    "UDEV_RULE",
    "UDEV_RULE_PATH",
    "create_action_listener",
    "create_hotkey_listener",
    "hotkey_backend_name",
]


def create_hotkey_listener(
    *,
    env: Mapping[str, str] | None = None,
    on_press: Callable[[], None],
    on_release: Callable[[], None],
    binding: HotkeyBinding | None = None,
    logger: logging.Logger | None = None,
) -> HotkeyListener:
    """Select the single-key hotkey backend for the session.

    X11 -> pynput (XRecord). Wayland/unknown -> evdev on /dev/input/event*
    (requires ``input`` group membership). ``NE_ASR_HOTKEY_BACKEND`` can force
    ``pynput`` or ``evdev``. Kept for backwards compatibility; the multi-action
    API is :func:`create_action_listener`.
    """
    env = os.environ if env is None else env
    log = logger or logging.getLogger("ne_asr.hotkey")
    key_binding = binding or hotkey_binding(env)
    session = detect_session(env)

    override = (env.get("NE_ASR_HOTKEY_BACKEND") or "").strip().lower()
    if override:
        if override not in ("pynput", "evdev"):
            raise HotkeyError(
                f"Unsupported NE_ASR_HOTKEY_BACKEND={override!r}. Use 'pynput' or 'evdev'."
            )
        backend = override
    elif session.session_type == "x11":
        backend = "pynput"
    else:
        backend = "evdev"

    if backend == "pynput":
        log.info("Hotkey backend: pynput (X11) for %s", key_binding.name)
        return PynputHotkeyListener(key_binding, on_press, on_release)
    log.info(
        "Hotkey backend: evdev (%s) for %s; requires membership in the 'input' group",
        session.session_type,
        key_binding.name,
    )
    return EvdevHotkeyListener(key_binding, on_press, on_release)
