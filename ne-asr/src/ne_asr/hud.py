"""Floating "listening" overlay shown while the microphone is recording.

A small undecorated window that reports the live state of dictation:

* a pulsing dot + "Listening…" while recording,
* the realtime (partial) transcript while the user is still speaking.

On GNOME Wayland there is no protocol for positioning or focus-stealing
windows, so the overlay appears where the compositor places it and takes
keyboard focus while it is mapped. The dictation flow is designed around
that: the overlay is hidden as soon as recording stops (state moves to
*transcribing*), which returns focus to the previously focused app seconds
before the final transcript is pasted into it.

The HUD is a plain GTK4 window, so it needs no extra system dependencies
beyond the ones the control panel already requires. All GTK work must
happen on the GLib main thread (the UI drives it through
``GLib.idle_add``).
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from typing import Any

LOGGER = logging.getLogger("ne_asr.hud")

#: Milliseconds between two pulse steps of the recording dot.
PULSE_INTERVAL_MS = 500


def _import_gtk() -> tuple[Any, Any, Any, Any]:
    """Import Gtk/GLib/Gdk/Pango, adding the system dist-packages path if needed."""
    try:
        import gi  # type: ignore[import-not-found]
    except ImportError:
        for candidate in (
            "/usr/lib/python3/dist-packages",
            "/usr/lib64/python3/dist-packages",
            "/usr/local/lib/python3/dist-packages",
        ):
            if os.path.isdir(candidate) and candidate not in sys.path:
                sys.path.append(candidate)
        import gi  # type: ignore[import-not-found]
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, GLib, Gtk, Pango  # type: ignore[import-not-found]

    return Gtk, GLib, Gdk, Pango


HUD_CSS = b"""
window.hud {
  background-color: transparent;
}
.hud-frame {
  background-color: rgba(16, 18, 26, 0.94);
  border: 1px solid rgba(255, 255, 255, 0.14);
  border-radius: 18px;
  padding: 14px 20px 16px 20px;
}
.hud-row {
  spacing: 10px;
}
.hud-dot {
  font-size: 17px;
  color: #ff5f57;
}
.hud-dot-idle {
  color: #6b7280;
}
.hud-title {
  font-size: 15px;
  font-weight: 700;
  color: #f5f7fb;
}
.hud-partial {
  font-size: 14px;
  color: #cdd6e4;
  margin-top: 8px;
}
.hud-partial-empty {
  color: #7d8799;
  font-style: italic;
}
.hud-audio-label { color: #9aa7b8; font-size: 10px; font-weight: 700; }
.hud-no-audio { color: #ff6b68; }
progressbar.hud-level trough {
  min-height: 7px;
  background-color: rgba(255,255,255,0.13);
  border-radius: 999px;
}
progressbar.hud-level progress {
  min-height: 7px;
  background-color: #38d982;
  border-radius: 999px;
}
"""


class ListeningHUD:
    """Floating overlay with the listening state and live transcript.

    Safe to construct without a display: :meth:`show` becomes a no-op when
    GTK is unavailable or window creation fails, so the control panel keeps
    working headless (tests, SSH sessions).
    """

    def __init__(
        self,
        *,
        application: Any | None = None,
        gtk: Any | None = None,
        glib: Any | None = None,
        gdk: Any | None = None,
        pango: Any | None = None,
    ) -> None:
        self._application = application
        self._Gtk = gtk
        self._GLib = glib
        self._Gdk = gdk
        self._Pango = pango
        self._window: Any | None = None
        self._dot: Any | None = None
        self._title: Any | None = None
        self._partial_label: Any | None = None
        self._level_bar: Any | None = None
        self._audio_status: Any | None = None
        self._pulse_on = True
        self._pulse_source: int | None = None
        self._visible = False
        self._destroyed = False

    # -- construction --------------------------------------------------------

    @property
    def available(self) -> bool:
        """True until :meth:`destroy` is called (window creation is lazy)."""
        return not self._destroyed

    @property
    def visible(self) -> bool:
        return self._visible

    def _ensure_modules(self) -> bool:
        if self._Gtk is not None:
            return True
        try:
            self._Gtk, self._GLib, self._Gdk, self._Pango = _import_gtk()
        except Exception as exc:  # noqa: BLE001 - HUD is optional
            LOGGER.info("Listening HUD unavailable (GTK4 not importable): %s", exc)
            return False
        return True

    def _build_window(self) -> bool:
        if self._window is not None or self._destroyed:
            return self._window is not None
        if not self._ensure_modules():
            return False
        Gtk = self._Gtk
        try:
            window = Gtk.Window(title="ne-asr listening")
            if self._application is not None:
                window.set_application(self._application)
            window.set_decorated(False)
            window.set_resizable(False)
            window.set_focusable(False)
            window.set_can_focus(False)
            window.set_hide_on_close(True)
            window.add_css_class("hud")

            frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            frame.add_css_class("hud-frame")

            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            row.add_css_class("hud-row")
            mic_icon = Gtk.Image.new_from_icon_name("audio-input-microphone")
            mic_icon.set_pixel_size(18)
            mic_icon.add_css_class("hud-dot")
            self._dot = mic_icon
            row.append(mic_icon)
            self._title = Gtk.Label(label="Listening…")
            self._title.add_css_class("hud-title")
            self._title.set_xalign(0.0)
            row.append(self._title)
            frame.append(row)

            meter_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            self._audio_status = Gtk.Label(label="MIC ACTIVE")
            self._audio_status.add_css_class("hud-audio-label")
            self._audio_status.set_xalign(0.0)
            meter_row.append(self._audio_status)
            self._level_bar = Gtk.ProgressBar()
            self._level_bar.add_css_class("hud-level")
            self._level_bar.set_hexpand(True)
            self._level_bar.set_fraction(0.0)
            meter_row.append(self._level_bar)
            frame.append(meter_row)

            self._partial_label = Gtk.Label(label="Speak now — live text appears here")
            self._partial_label.add_css_class("hud-partial")
            self._partial_label.add_css_class("hud-partial-empty")
            self._partial_label.set_xalign(0.0)
            self._partial_label.set_wrap(True)
            self._partial_label.set_max_width_chars(44)
            if self._Pango is not None:
                self._partial_label.set_ellipsize(self._Pango.EllipsizeMode.END)
            frame.append(self._partial_label)

            window.set_child(frame)
            window.set_default_size(440, -1)
            self._install_css()
            self._window = window
        except Exception as exc:  # noqa: BLE001 - HUD must never break the UI
            LOGGER.warning("Could not create the listening HUD: %s", exc)
            self._window = None
            return False
        return True

    def _install_css(self) -> None:
        Gtk, Gdk = self._Gtk, self._Gdk
        provider = Gtk.CssProvider()
        with contextlib.suppress(Exception):
            if hasattr(provider, "load_from_string"):
                provider.load_from_string(HUD_CSS)
            else:
                provider.load_from_data(HUD_CSS)
        display = Gdk.Display.get_default()
        if display is not None:
            with contextlib.suppress(Exception):
                Gtk.StyleContext.add_provider_for_display(
                    display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )

    # -- public API (GLib main thread only) ----------------------------------

    def show(self, *, status: str = "Listening…") -> None:
        """Map the overlay (no-op when GTK/HUD is unavailable)."""
        if self._destroyed or self._visible:
            if self._visible:
                self.set_status(status)
            return
        if not self._build_window():
            return
        try:
            self.set_status(status)
            # Reset any live line left over from a previous recording.
            self.set_partial("")
            # set_visible (not present()): map the window without explicitly
            # requesting keyboard focus. GNOME still focuses newly mapped
            # windows, which is why the flow hides the HUD before injecting.
            self._window.set_visible(True)
            self._visible = True
            self._start_pulse()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Could not show the listening HUD: %s", exc)
            self._visible = False

    def hide(self) -> None:
        """Unmap the overlay and return focus to the previously focused app."""
        self._stop_pulse()
        window = self._window
        self._visible = False
        if window is None:
            return
        try:
            window.set_visible(False)
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("Hiding the listening HUD failed: %s", exc)

    def set_status(self, text: str) -> None:
        if self._title is not None:
            with contextlib.suppress(Exception):
                self._title.set_text(text)

    def set_partial(self, text: str) -> None:
        """Show the newest live transcript line (empty = placeholder)."""
        if self._partial_label is None:
            return
        with contextlib.suppress(Exception):
            stripped = (text or "").strip()
            if stripped:
                self._partial_label.set_text(stripped)
                self._partial_label.remove_css_class("hud-partial-empty")
            else:
                self._partial_label.set_text("Speak now — live text appears here")
                self._partial_label.add_css_class("hud-partial-empty")

    def set_audio_level(self, level: float, *, has_audio: bool = True) -> None:
        """Update the live input meter and its no-signal state."""
        if self._level_bar is not None:
            with contextlib.suppress(Exception):
                self._level_bar.set_fraction(max(0.0, min(1.0, float(level))))
        if self._audio_status is not None:
            with contextlib.suppress(Exception):
                self._audio_status.set_text("MIC ACTIVE" if has_audio else "NO AUDIO · CHECK MIC")
                if has_audio:
                    self._audio_status.remove_css_class("hud-no-audio")
                else:
                    self._audio_status.add_css_class("hud-no-audio")

    def destroy(self) -> None:
        """Tear the overlay down (window close / app shutdown)."""
        self._destroyed = True
        self._stop_pulse()
        window, self._window = self._window, None
        self._visible = False
        if window is None:
            return
        with contextlib.suppress(Exception):
            window.destroy()

    # -- pulse animation -----------------------------------------------------

    def _start_pulse(self) -> None:
        if self._pulse_source is not None or self._GLib is None:
            return
        self._pulse_on = True
        self._pulse_source = self._GLib.timeout_add(
            PULSE_INTERVAL_MS, self._pulse_step
        )

    def _stop_pulse(self) -> None:
        if self._pulse_source is not None and self._GLib is not None:
            with contextlib.suppress(Exception):
                self._GLib.source_remove(self._pulse_source)
        self._pulse_source = None

    def _pulse_step(self) -> bool:
        if self._destroyed or not self._visible or self._dot is None:
            self._pulse_source = None
            return False
        self._pulse_on = not self._pulse_on
        with contextlib.suppress(Exception):
            if self._pulse_on:
                self._dot.remove_css_class("hud-dot-idle")
            else:
                self._dot.add_css_class("hud-dot-idle")
        return True
