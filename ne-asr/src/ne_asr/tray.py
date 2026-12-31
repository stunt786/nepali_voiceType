"""Optional tray/status indicator (pystray + Pillow).

``pystray`` and ``PIL`` are optional dependencies (``pip install -e ".[tray]"``).
Every import and GUI operation is guarded so a missing tray dependency or an
unavailable desktop tray (for example GNOME without an AppIndicator extension)
never breaks the CLI injector: :func:`create_tray` simply returns ``None`` and
the caller keeps printing state transitions to stdout.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from typing import Any, Callable

LOGGER = logging.getLogger("ne_asr.tray")

STATE_COLORS: dict[str, tuple[int, int, int, int]] = {
    "idle": (120, 120, 120, 255),
    "recording": (220, 40, 40, 255),
    "transcribing": (240, 160, 20, 255),
    "error": (160, 30, 160, 255),
}


def _make_icon_image(color: tuple[int, int, int, int]) -> Any:
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((6, 6, 58, 58), fill=color, outline=(255, 255, 255, 255), width=4)
    return image


class StatusTray:
    """Small pystray status indicator with four states.

    ``start`` spawns the tray loop in a daemon thread and returns immediately;
    all pystray calls are wrapped so failures only disable the tray icon.
    """

    def __init__(
        self,
        *,
        app_name: str = "ne-asr",
        hotkey_name: str = "right_alt",
        on_quit: Callable[[], None] | None = None,
    ) -> None:
        self._app_name = app_name
        self._hotkey_name = hotkey_name
        self._on_quit = on_quit
        self._pystray: Any | None = None
        self._icon: Any | None = None
        self._thread: threading.Thread | None = None
        self._state = "idle"
        self._message = "starting"
        self._lock = threading.Lock()
        self._failed = False

    @property
    def state(self) -> str:
        return self._state

    def _title(self) -> str:
        # Some tray backends (X11 system tray via python-xlib) encode window
        # titles as latin-1 and raise on non-ASCII characters. Keep the title
        # ASCII-only so a Devanagari transcript in an error message cannot
        # break the tray update.
        base = f"{self._app_name} ({self._hotkey_name}) - {self._state}"
        title = f"{base}: {self._message}" if self._message else base
        return title.encode("ascii", "replace").decode("ascii")

    def start(self) -> bool:
        """Create the tray icon and run it in the background. Returns success."""
        try:
            import pystray
        except Exception as exc:  # noqa: BLE001 - optional dependency / no display
            LOGGER.info("Tray indicator disabled (pystray unavailable: %s)", exc)
            return False

        self._pystray = pystray
        try:
            with self._lock:
                image = _make_icon_image(STATE_COLORS.get(self._state, STATE_COLORS["idle"]))
                title = self._title()

            def _quit(icon: Any, _item: Any) -> None:
                if self._on_quit is not None:
                    with contextlib.suppress(Exception):
                        self._on_quit()
                with contextlib.suppress(Exception):
                    icon.stop()

            menu = pystray.Menu(pystray.MenuItem("Quit", _quit))
            self._icon = pystray.Icon("ne-asr", image, title, menu)
            self._thread = threading.Thread(
                target=self._run_icon, name="ne-asr-tray", daemon=True
            )
            self._thread.start()
            return True
        except Exception as exc:  # noqa: BLE001 - tray must never break dictation
            LOGGER.warning(
                "Tray indicator unavailable (%s); continuing with CLI status only",
                exc,
            )
            self._failed = True
            self._icon = None
            return False

    def _run_icon(self) -> None:
        icon = self._icon
        if icon is None:
            return
        try:
            icon.run()
        except Exception as exc:  # noqa: BLE001
            self._failed = True
            LOGGER.warning("Tray icon stopped: %s", exc)

    def set_state(self, state: str, message: str = "") -> None:
        """Update the tray color/tooltip. Safe before start and after failure."""
        with self._lock:
            self._state = state
            self._message = message
            icon = self._icon
            pystray = self._pystray
        if icon is None or pystray is None or self._failed:
            return
        try:
            icon.icon = _make_icon_image(
                STATE_COLORS.get(state, STATE_COLORS["error"])
            )
            icon.title = self._title()
            icon.update_menu()
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Could not update tray icon: %s", exc)

    def stop(self) -> None:
        icon, self._icon = self._icon, None
        thread, self._thread = self._thread, None
        if icon is not None:
            with contextlib.suppress(Exception):
                icon.stop()
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)


def create_tray(
    *,
    hotkey_name: str = "right_alt",
    on_quit: Callable[[], None] | None = None,
    logger: logging.Logger | None = None,
) -> StatusTray | None:
    """Return a :class:`StatusTray` if optional tray deps are importable.

    Missing ``pystray``/``Pillow`` is not an error; the caller falls back to
    stdout state feedback.
    """
    log = logger or LOGGER
    try:
        import PIL  # noqa: F401
        import pystray  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - optional extras
        log.info(
            "Tray indicator disabled (%s). Optional install: "
            "python -m pip install -e '.[tray]'",
            exc,
        )
        return None
    return StatusTray(hotkey_name=hotkey_name, on_quit=on_quit)
