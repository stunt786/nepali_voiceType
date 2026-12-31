"""GTK4 desktop control panel for ne-asr.

The window provides:

* **Enable Microphone Access** — probes the default input device through
  PortAudio/PipeWire, reports the captured level, and points at GNOME privacy
  settings when microphone access is disabled or unavailable.
* **Start Listening / Stop Listening** — controls the asr-daemon directly,
  shows the realtime (partial) transcript while you speak and the final
  transcript afterwards. Global shortcuts insert the transcript into the
  focused app from anywhere.
* **Floating listening HUD** — a small overlay with a pulsing dot and the
  live transcript while recording (see :mod:`ne_asr.hud`).
* **Global shortcuts** — change push-to-talk, toggle listening, start
  listening and stop listening bindings with a key-capture dialog; settings
  are stored in ``~/.config/ne-asr/settings.json`` and applied live.

The GTK4 bindings come from Ubuntu's system ``python3-gi`` package. When they
are not on the venv path, ``/usr/lib/python3/dist-packages`` is appended so the
same Python environment can run the UI and the daemon client.

Run with ``python -m ne_asr.ui``, ``ne-asr-ui`` or ``scripts/run_ui.sh``.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from ne_asr import config, protocol
from ne_asr.audio import (
    MicrophoneProbe,
    microphone_disabled_by_os,
    probe_microphone,
)
from ne_asr.config import ConfigError, server_port
from ne_asr.hud import ListeningHUD
from ne_asr.hotkey import (
    HotkeyError,
    create_action_listener,
    hotkey_backend_name,
)
from ne_asr.inject import detect_session
from ne_asr.injector import (
    SHUTDOWN_TIMEOUT_S,
    STATE_ERROR,
    STATE_IDLE,
    STATE_RECORDING,
    STATE_TRANSCRIBING,
    DaemonClient,
    DaemonClientError,
    InjectorController,
    _stop_owned_daemon,
    ensure_daemon,
)
from ne_asr.settings import (
    Settings,
    SettingsError,
    effective_shortcut_bindings,
    load_settings,
    save_settings,
    settings_path as default_settings_path,
)
from ne_asr.shortcuts import (
    ACTION_DESCRIPTIONS,
    ACTION_LABELS,
    ACTION_PUSH_TO_TALK,
    SHORTCUT_ACTIONS,
    KEY_DEFS,
    Shortcut,
    ShortcutError,
    is_modifier,
    parse_shortcut,
    shortcut_map_to_texts,
    validate_shortcut_map,
)

LOGGER = logging.getLogger("ne_asr.ui")


def _import_gtk() -> tuple[Any, Any, Any, Any, Any]:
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
    from gi.repository import Gdk, Gio, GLib, Gtk, Pango  # type: ignore[import-not-found]

    return Gio, GLib, Gtk, Gdk, Pango


GTK_IMPORT_ERROR: Exception | None = None
try:
    Gio, GLib, Gtk, Gdk, Pango = _import_gtk()
except Exception as exc:  # pragma: no cover - depends on system packages
    GTK_IMPORT_ERROR = exc
    Gio = GLib = Gtk = Gdk = Pango = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# GTK shortcut capture helpers
# ---------------------------------------------------------------------------

_GDK_MODIFIER_KEYS: dict[str, str] = {
    "Alt_L": "alt",
    "Alt_R": "right_alt",
    "ISO_Level3_Shift": "right_alt",
    "Control_L": "ctrl",
    "Control_R": "right_ctrl",
    "Shift_L": "shift",
    "Shift_R": "right_shift",
    "Super_L": "super",
    "Super_R": "right_super",
    "Meta_L": "super",
    "Meta_R": "right_super",
}

_GDK_MAIN_KEYS: dict[str, str] = {
    "space": "space",
    "Return": "enter",
    "KP_Enter": "enter",
    "Tab": "tab",
    "BackSpace": "backspace",
    "Delete": "delete",
    "Insert": "insert",
    "Home": "home",
    "End": "end",
    "Page_Up": "pageup",
    "Page_Down": "pagedown",
    "Up": "up",
    "Down": "down",
    "Left": "left",
    "Right": "right",
    "comma": "comma",
    "period": "period",
    "slash": "slash",
    "semicolon": "semicolon",
    "apostrophe": "apostrophe",
    "minus": "minus",
    "equal": "equal",
    "bracketleft": "leftbrace",
    "bracketright": "rightbrace",
    "backslash": "backslash",
    "grave": "grave",
}
for _index in range(1, 13):
    _GDK_MAIN_KEYS[f"F{_index}"] = f"f{_index}"
for _digit in range(10):
    _GDK_MAIN_KEYS[f"KP_{_digit}"] = str(_digit)


def gdk_keyval_to_key_name(keyval: int) -> str | None:
    """Map a GTK/GDK keyval to a canonical shortcut key name (or None)."""
    if Gdk is None:
        return None
    name = Gdk.keyval_name(int(keyval))
    if not name:
        return None
    if name in _GDK_MODIFIER_KEYS:
        return _GDK_MODIFIER_KEYS[name]
    if name in _GDK_MAIN_KEYS:
        return _GDK_MAIN_KEYS[name]
    try:
        lower_keyval = Gdk.keyval_to_lower(int(keyval))
    except Exception:  # pragma: no cover - defensive
        lower_keyval = int(keyval)
    lower = Gdk.keyval_name(lower_keyval) or name
    if len(lower) == 1 and lower.isalnum():
        return lower.lower()
    if lower in _GDK_MAIN_KEYS:
        return _GDK_MAIN_KEYS[lower]
    return None


def is_gdk_escape(keyval: int) -> bool:
    if Gdk is None:
        return False
    return Gdk.keyval_name(int(keyval)) == "Escape" or int(keyval) == getattr(
        Gdk, "KEY_Escape", 0xFF1B
    )


class _CaptureCancelled:
    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return "CAPTURE_CANCELLED"


CAPTURE_CANCELLED = _CaptureCancelled()


class _ShortcutCaptureDialog(Gtk.Window if Gtk is not None else object):  # type: ignore[misc]
    """Modal key-capture dialog for assigning one shortcut action."""

    def __init__(
        self,
        *,
        parent: Any,
        action: str,
        validator: Callable[[Shortcut | None], str | None],
        on_done: Callable[[Any], None],
    ) -> None:
        super().__init__(
            transient_for=parent,
            modal=True,
            title=f"Set shortcut — {ACTION_LABELS[action]}",
        )
        self.action = action
        self._validator = validator
        self._on_done: Callable[[Any], None] | None = on_done
        self._done = False
        self._down: list[str] = []
        self._seen: list[str] = []
        self._gesture_failed = False
        self.set_default_size(480, 240)
        self.set_resizable(False)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(20)
        box.set_margin_bottom(18)
        box.set_margin_start(22)
        box.set_margin_end(22)

        heading = Gtk.Label(label=ACTION_LABELS[action])
        heading.set_xalign(0.0)
        heading.add_css_class("section-title")
        box.append(heading)

        description = Gtk.Label(label=ACTION_DESCRIPTIONS[action])
        description.set_xalign(0.0)
        description.set_wrap(True)
        description.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        description.add_css_class("muted")
        box.append(description)

        self.preview_label = Gtk.Label(label="Press a key combination…")
        self.preview_label.set_xalign(0.0)
        self.preview_label.set_wrap(True)
        self.preview_label.add_css_class("capture-preview")
        box.append(self.preview_label)

        self.error_label = Gtk.Label(label="")
        self.error_label.set_xalign(0.0)
        self.error_label.set_wrap(True)
        self.error_label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.error_label.add_css_class("error-text")
        box.append(self.error_label)

        hint = Gtk.Label(
            label=(
                "Supported: letters, digits, F1–F12, Space, Enter, arrows, "
                "Home/End/Delete/Insert/Page Up/Page Down and common "
                "punctuation, with Ctrl/Alt/Shift/Super. A single key must be "
                "a right-side modifier (e.g. Right Alt), an F-key, or a "
                "navigation key. Press Esc to cancel."
            )
        )
        hint.set_xalign(0.0)
        hint.set_wrap(True)
        hint.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        hint.add_css_class("muted")
        box.append(hint)

        button_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.clear_button = Gtk.Button(label="Clear (Unassign)")
        self.clear_button.connect("clicked", self._on_clear_clicked)
        button_row.append(self.clear_button)
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        button_row.append(spacer)
        self.cancel_button = Gtk.Button(label="Cancel")
        self.cancel_button.connect("clicked", lambda *_: self._finish(CAPTURE_CANCELLED))
        button_row.append(self.cancel_button)
        box.append(button_row)
        self.set_child(box)

        key_controller = Gtk.EventControllerKey()
        key_controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_controller.connect("key-pressed", self._on_key_pressed_event)
        key_controller.connect("key-released", self._on_key_released_event)
        self.add_controller(key_controller)
        self.connect("close-request", self._on_close_request)

    # -- event plumbing ----------------------------------------------------

    def _on_key_pressed_event(
        self, _controller: Any, keyval: int, _keycode: int, _state: int
    ) -> bool:
        return self.handle_key_pressed(keyval)

    def _on_key_released_event(
        self, _controller: Any, keyval: int, _keycode: int, _state: int
    ) -> bool:
        return self.handle_key_released(keyval)

    def _on_close_request(self, *_args: Any) -> bool:
        if not self._done:
            self._finish(CAPTURE_CANCELLED)
            return True
        return False

    # -- capture state machine ---------------------------------------------

    def handle_key_pressed(self, keyval: int) -> bool:
        if self._done:
            return True
        if is_gdk_escape(keyval):
            self._finish(CAPTURE_CANCELLED)
            return True
        key_name = gdk_keyval_to_key_name(keyval)
        if key_name is None:
            raw = Gdk.keyval_name(int(keyval)) if Gdk is not None else str(keyval)
            self._show_error(
                f"Unsupported key {raw or keyval!r}. Use letters, digits, "
                "F1–F12, space or common punctuation, optionally with modifiers."
            )
            return True
        if key_name in self._down:
            return True  # auto-repeat
        self._down.append(key_name)
        if key_name not in self._seen:
            self._seen.append(key_name)
        self.error_label.set_text("")
        if self._gesture_failed:
            return True
        self._update_preview()
        if not is_modifier(key_name):
            self._attempt(tuple(self._seen))
        return True

    def handle_key_released(self, keyval: int) -> bool:
        if self._done:
            return True
        key_name = gdk_keyval_to_key_name(keyval)
        if key_name is None:
            return True
        if key_name in self._down:
            self._down.remove(key_name)
        if self._gesture_failed:
            if not self._down:
                self._gesture_failed = False
                self._seen.clear()
                self._update_preview()
            return True
        if not self._down:
            if len(self._seen) == 1 and is_modifier(self._seen[0]):
                self._attempt(tuple(self._seen))
            else:
                self._seen.clear()
                self._update_preview()
        else:
            self._update_preview()
        return True

    def _attempt(self, keys: tuple[str, ...]) -> None:
        try:
            shortcut = parse_shortcut("+".join(keys))
        except ShortcutError as exc:
            self._reject(str(exc))
            return
        error = self._validator(shortcut)
        if error:
            self._reject(error)
            return
        self._finish(shortcut)

    def _reject(self, message: str) -> None:
        self._show_error(message)
        self._seen.clear()
        if self._down:
            self._gesture_failed = True
        else:
            self._gesture_failed = False
            self._update_preview()

    def _show_error(self, message: str) -> None:
        self.error_label.set_text(message)

    def _update_preview(self) -> None:
        if not self._down and not self._seen:
            self.preview_label.set_text("Press a key combination…")
            return
        keys = self._seen or self._down
        labels = [KEY_DEFS[name].label for name in keys if name in KEY_DEFS]
        text = " + ".join(labels)
        if self._down and all(is_modifier(name) for name in self._down):
            text += " + …"
        self.preview_label.set_text(text)

    def _on_clear_clicked(self, *_args: Any) -> None:
        if self._done:
            return
        error = self._validator(None)
        if error:
            self._show_error(error)
            return
        self._finish(None)

    def cancel(self) -> None:
        if not self._done:
            self._finish(CAPTURE_CANCELLED)

    def _finish(self, result: Any) -> None:
        if self._done:
            return
        self._done = True
        callback, self._on_done = self._on_done, None
        close_fn = getattr(self, "close", None)
        if close_fn is not None:
            with contextlib.suppress(Exception):
                close_fn()
        if callback is not None:
            callback(result)


# ---------------------------------------------------------------------------
# Unavailable injector fallback (so UI can still show transcripts)
# ---------------------------------------------------------------------------


class _UnavailableInjector:
    def __init__(self, reason: str) -> None:
        self.name = "unavailable"
        self._reason = reason

    def is_available(self) -> tuple[bool, str]:
        return False, self._reason

    def inject(self, text: str) -> bool:
        return False


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------


class DictationWindow(Gtk.ApplicationWindow if Gtk is not None else object):  # type: ignore[misc]
    """Control panel window; also exposed for UI smoke tests."""

    def __init__(
        self,
        app: Any,
        *,
        port: int,
        settings_path: Path | None = None,
        ensure_daemon_fn: Callable[..., Any] = ensure_daemon,
        injector_factory: Callable[[], Any] | None = None,
        probe_fn: Callable[[], MicrophoneProbe] = probe_microphone,
        privacy_fn: Callable[[], bool | None] = microphone_disabled_by_os,
        listener_builder: Callable[..., Any] = create_action_listener,
        auto_start: bool = True,
        client_factory: Callable[[int], Any] | None = None,
        hud_enabled: bool | None = None,
    ) -> None:
        super().__init__(application=app)
        self.set_title("ne-asr — Nepali/English Dictation")
        self.set_default_size(900, 700)
        self.set_icon_name("audio-input-microphone")

        self.port = port
        self._settings_path = (
            Path(settings_path) if settings_path is not None else default_settings_path()
        )
        self._ensure_daemon_fn = ensure_daemon_fn
        self._injector_factory = injector_factory
        self._probe_fn = probe_fn
        self._privacy_fn = privacy_fn
        self._listener_builder = listener_builder
        self._client_factory = client_factory
        self._hud_enabled = (
            config.hud_enabled() if hud_enabled is None else bool(hud_enabled)
        )

        self._closing = False
        self._worker_thread: threading.Thread | None = None
        self._controller: InjectorController | None = None
        self._client: Any = None
        self._owned_daemon = False
        self._daemon_process: Any = None
        self._daemon_ready = False
        self._controller_ready = False
        self._mic_enabled = False
        self._mic_probing = False
        self._state = STATE_IDLE
        self._capture_dialog: _ShortcutCaptureDialog | None = None
        self._last_transcript = ""
        self._last_partial = ""
        self._recording_started_at = 0.0
        self._hud: ListeningHUD | None = None
        if self._hud_enabled and Gtk is not None:
            self._hud = ListeningHUD()
        self._signal_received = False

        self._settings = Settings.defaults()
        self._settings_error: str | None = None
        self._shortcuts: dict[str, Shortcut | None] = validate_shortcut_map(
            Settings.defaults().shortcuts, fill_defaults=True
        )
        try:
            self._settings = load_settings(path=self._settings_path)
        except SettingsError as exc:
            self._settings_error = str(exc)
        try:
            self._shortcuts = effective_shortcut_bindings(self._settings)
        except SettingsError as exc:
            if self._settings_error is None:
                self._settings_error = str(exc)
            self._shortcuts = validate_shortcut_map(
                self._settings.shortcuts, fill_defaults=True
            )
        if self._settings.model_repo:
            os.environ[config.ENV_MODEL_REPOS] = self._settings.model_repo

        self._build_ui()
        self._install_css()
        self._refresh_shortcut_labels()
        self._refresh_controls()
        self.connect("close-request", self._on_close_request)

        if self._settings_error:
            self._append_activity_line(f"Settings warning: {self._settings_error}")
            self._set_shortcuts_status(
                f"Shortcut warning: {self._settings_error}", "error-text"
            )
        else:
            self._append_activity_line(
                f"Settings loaded from {self._settings_path}"
            )
        self._append_activity_line(
            f"Microphone: click Enable Microphone Access to verify the default input device."
        )
        if auto_start:
            self.start_backend()

    # -- widget construction ------------------------------------------------

    @staticmethod
    def _label(
        text: str,
        css_class: str | None = None,
        *,
        wrap: bool = False,
        xalign: float = 0.0,
        selectable: bool = False,
    ) -> Any:
        label = Gtk.Label(label=text)
        label.set_xalign(xalign)
        if wrap:
            label.set_wrap(True)
            label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            label.set_hexpand(True)
        if css_class:
            label.add_css_class(css_class)
        if selectable:
            label.set_selectable(True)
        return label

    @staticmethod
    def _make_card() -> tuple[Any, Any]:
        frame = Gtk.Frame()
        frame.add_css_class("card")
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        body.add_css_class("card-body")
        frame.set_child(body)
        return frame, body

    def _build_ui(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        root.add_css_class("app-root")
        root.set_margin_top(20)
        root.set_margin_bottom(20)
        root.set_margin_start(22)
        root.set_margin_end(22)

        # Header + state.
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        heading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title = self._label("ne-asr Dictation", "app-title")
        title.set_hexpand(True)
        heading.append(title)
        heading.append(
            self._label(
                "Offline Nepali/English dictation · systemwide voice input",
                "app-subtitle",
            )
        )
        header.append(heading)
        self.status_pill = Gtk.Label(label="Idle")
        self.status_pill.add_css_class("status-pill")
        self.status_pill.add_css_class("status-idle")
        self.status_pill.set_valign(Gtk.Align.CENTER)
        header.append(self.status_pill)
        root.append(header)
        self.status_detail_label = self._label(
            "Starting ASR daemon…", "muted", wrap=True
        )
        root.append(self.status_detail_label)

        # Keep the main controls discoverable without making users scroll
        # through diagnostics and shortcut configuration to reach dictation.
        self.tabs = Gtk.Notebook()
        self.tabs.set_scrollable(True)
        self.tabs.set_hexpand(True)
        self.tabs.set_vexpand(True)
        root.append(self.tabs)

        def add_tab(child: Any, title: str, icon: str) -> None:
            tab = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
            image = Gtk.Image.new_from_icon_name(icon)
            image.set_pixel_size(16)
            tab.append(image)
            tab.append(Gtk.Label(label=title))
            self.tabs.append_page(child, tab)

        settings_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        for page in (settings_page,):
            page.set_margin_top(14)
            page.set_margin_bottom(8)
            page.set_margin_start(2)
            page.set_margin_end(2)

        # Microphone card.
        mic_frame, mic_body = self._make_card()
        mic_body.append(self._label("Microphone", "section-title"))
        self.mic_device_label = self._label(
            "Default input device (not checked yet)", "muted", wrap=True
        )
        mic_body.append(self.mic_device_label)
        mic_buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.mic_button = Gtk.Button(label="Enable Microphone Access")
        self.mic_button.add_css_class("suggested-action")
        self.mic_button.connect("clicked", self._on_mic_clicked)
        self.mic_button.set_tooltip_text(
            "Open the default input device briefly to verify microphone access "
            "and show the detected level."
        )
        mic_buttons.append(self.mic_button)
        self.mic_settings_button = Gtk.Button(label="Open Privacy Settings")
        self.mic_settings_button.set_tooltip_text(
            "Open GNOME Settings → Privacy & Security to turn on microphone access."
        )
        self.mic_settings_button.connect("clicked", self._on_open_privacy_settings)
        mic_buttons.append(self.mic_settings_button)
        mic_body.append(mic_buttons)
        self.mic_status_label = self._label(
            "Not checked. Click Enable Microphone Access to test the default input device.",
            "muted",
            wrap=True,
        )
        mic_body.append(self.mic_status_label)
        settings_page.append(mic_frame)

        model_frame, model_body = self._make_card()
        model_body.append(self._label("Speech recognition model", "section-title"))
        model_body.append(self._label(
            "Choose which offline Nepali/English model the app loads. The change applies when the ASR service next starts.",
            "muted", wrap=True
        ))
        self.model_options = ["Automatic (recommended)", *config.DEFAULT_MODEL_REPOS]
        model_strings = Gtk.StringList.new(self.model_options)
        self.model_dropdown = Gtk.DropDown.new(model_strings, None)
        selected_model = self._settings.model_repo
        self.model_dropdown.set_selected(
            self.model_options.index(selected_model)
            if selected_model in self.model_options else 0
        )
        self.model_dropdown.connect("notify::selected", self._on_model_selected)
        model_body.append(self.model_dropdown)
        self.model_status_label = self._label("", "muted", wrap=True)
        model_body.append(self.model_status_label)
        settings_page.append(model_frame)

        # Listening card.
        listen_frame, listen_body = self._make_card()
        listen_body.append(self._label("Listening", "section-title"))
        listen_buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.start_button = Gtk.Button()
        start_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        start_icon = Gtk.Image.new_from_icon_name("audio-input-microphone")
        start_icon.set_pixel_size(19)
        start_content.append(start_icon)
        start_content.append(Gtk.Label(label="Start Listening"))
        self.start_button.set_child(start_content)
        self.start_button.add_css_class("listen-button")
        self.start_button.add_css_class("suggested-action")
        self.start_button.set_hexpand(True)
        self.start_button.connect("clicked", self._on_start_clicked)
        listen_buttons.append(self.start_button)
        self.stop_button = Gtk.Button(label="■  Stop Listening")
        self.stop_button.add_css_class("listen-button")
        self.stop_button.add_css_class("destructive-action")
        self.stop_button.set_hexpand(True)
        self.stop_button.connect("clicked", self._on_stop_clicked)
        listen_buttons.append(self.stop_button)
        listen_body.append(listen_buttons)

        # Realtime (partial) transcript shown while the user is still speaking.
        partial_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        partial_title = self._label("Live", "live-badge")
        partial_header.append(partial_title)
        partial_hint = self._label(
            "updates while you speak", "muted"
        )
        partial_header.append(partial_hint)
        listen_body.append(partial_header)
        self.partial_label = self._label(
            "Live transcript appears here while you speak.", "partial-text", wrap=True
        )
        self.partial_label.add_css_class("partial-empty")
        self.partial_label.set_selectable(False)
        listen_body.append(self.partial_label)

        listen_body.append(
            self._label(
                "Start Listening records from the default microphone until you "
                "click Stop Listening or press your Stop listening / Toggle "
                "listening shortcut. The final transcript appears below (and "
                "stays on the Copy button) without being inserted into another "
                "window. To insert dictation into an app, focus that app and "
                "use a global shortcut: hold Push-to-talk, or start/stop with "
                "your shortcuts — the text lands at the caret in word "
                "processors, browsers and editors.",
                "muted",
                wrap=True,
            )
        )

        transcript_header = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=8
        )
        transcript_title = self._label("Transcript", "section-title")
        transcript_title.set_hexpand(True)
        transcript_header.append(transcript_title)
        self.transcript_meta_label = self._label("No transcript yet", "muted")
        transcript_header.append(self.transcript_meta_label)
        self.copy_button = Gtk.Button(label="Copy")
        self.copy_button.set_sensitive(False)
        self.copy_button.connect("clicked", self._on_copy_clicked)
        transcript_header.append(self.copy_button)
        self.clear_button = Gtk.Button(label="Clear")
        self.clear_button.set_sensitive(False)
        self.clear_button.connect("clicked", self._on_clear_transcript_clicked)
        transcript_header.append(self.clear_button)
        listen_body.append(transcript_header)

        self.transcript_view = Gtk.TextView()
        self.transcript_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.transcript_view.set_editable(False)
        self.transcript_view.set_cursor_visible(False)
        self.transcript_view.set_top_margin(8)
        self.transcript_view.set_bottom_margin(8)
        self.transcript_view.set_left_margin(8)
        self.transcript_view.set_right_margin(8)
        self.transcript_view.add_css_class("transcript")
        transcript_scroller = Gtk.ScrolledWindow()
        transcript_scroller.set_policy(
            Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC
        )
        transcript_scroller.set_min_content_height(96)
        transcript_scroller.set_hexpand(True)
        transcript_scroller.set_child(self.transcript_view)
        transcript_frame = Gtk.Frame()
        transcript_frame.set_child(transcript_scroller)
        listen_body.append(transcript_frame)
        # Listening controls and transcript preview live only in the floating
        # HUD; keep these widgets detached for the existing state controller.

        # Shortcuts card.
        shortcuts_frame, shortcuts_body = self._make_card()
        shortcuts_body.append(self._label("Global shortcuts", "section-title"))
        shortcuts_body.append(
            self._label(
                "Click Change and press a key combination. Shortcuts work "
                "system-wide while ne-asr is running.",
                "muted",
                wrap=True,
            )
        )
        grid = Gtk.Grid(column_spacing=12, row_spacing=8)
        grid.set_hexpand(True)
        self.shortcut_labels: dict[str, Any] = {}
        self.shortcut_buttons: dict[str, Any] = {}
        for row_index, action in enumerate(SHORTCUT_ACTIONS):
            action_label = self._label(ACTION_LABELS[action], "shortcut-action")
            action_label.set_tooltip_text(ACTION_DESCRIPTIONS[action])
            action_label.set_hexpand(True)
            binding_label = self._label("", "binding")
            binding_label.set_halign(Gtk.Align.START)
            change_button = Gtk.Button(label="Change…")
            change_button.set_tooltip_text(ACTION_DESCRIPTIONS[action])
            change_button.connect(
                "clicked", lambda _b, a=action: self._begin_capture(a)
            )
            self.shortcut_labels[action] = binding_label
            self.shortcut_buttons[action] = change_button
            grid.attach(action_label, 0, row_index, 1, 1)
            grid.attach(binding_label, 1, row_index, 1, 1)
            grid.attach(change_button, 2, row_index, 1, 1)
        shortcuts_body.append(grid)

        shortcuts_buttons = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=8
        )
        self.reset_shortcuts_button = Gtk.Button(label="Reset to Defaults")
        self.reset_shortcuts_button.connect("clicked", self._on_reset_shortcuts_clicked)
        shortcuts_buttons.append(self.reset_shortcuts_button)
        self.retry_shortcuts_button = Gtk.Button(label="Retry Shortcut Listener")
        self.retry_shortcuts_button.connect("clicked", self._on_retry_shortcuts_clicked)
        shortcuts_buttons.append(self.retry_shortcuts_button)
        shortcuts_body.append(shortcuts_buttons)
        self.shortcuts_status_label = self._label(
            "Shortcuts start when the daemon is ready.", "muted", wrap=True
        )
        shortcuts_body.append(self.shortcuts_status_label)
        settings_page.append(shortcuts_frame)

        # Activity log card.
        activity_frame, activity_body = self._make_card()
        activity_body.append(self._label("Activity", "section-title"))
        self.activity_view = Gtk.TextView()
        self.activity_view.set_editable(False)
        self.activity_view.set_cursor_visible(False)
        self.activity_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.activity_view.set_monospace(True)
        self.activity_view.set_top_margin(6)
        self.activity_view.set_bottom_margin(6)
        self.activity_view.set_left_margin(6)
        self.activity_view.set_right_margin(6)
        self.activity_view.add_css_class("activity")
        activity_scroller = Gtk.ScrolledWindow()
        activity_scroller.set_policy(
            Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC
        )
        activity_scroller.set_min_content_height(110)
        activity_scroller.set_hexpand(True)
        activity_scroller.set_child(self.activity_view)
        activity_body.append(activity_scroller)
        settings_page.append(activity_frame)
        add_tab(settings_page, "Settings", "emblem-system-symbolic")

        # Footer.
        self.daemon_status_label = self._label(
            f"ASR daemon (127.0.0.1:{self.port}): starting…",
            "muted",
            wrap=True,
        )
        root.append(self.daemon_status_label)
        self.config_label = self._label(
            f"Settings: {self._settings_path}", "muted", wrap=True, selectable=True
        )
        root.append(self.config_label)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_hexpand(True)
        scroller.set_vexpand(True)
        scroller.set_child(root)
        self.set_child(scroller)

    def _install_css(self) -> None:
        css = b"""
        window { background-color: #eef1f6; }
        .app-root { background-color: #eef1f6; }
        .app-title { font-size: 25px; font-weight: 800; color: #0f172a; }
        .app-subtitle { font-size: 12px; color: #64748b; }
        .section-title { font-size: 14px; font-weight: 700; color: #1e293b; }
        .muted { color: #64748b; font-size: 12px; }
        .binding { font-weight: 700; color: #0f172a; }
        .shortcut-action { font-weight: 600; color: #334155; }

        frame { background-color: transparent; border: none; }
        .card-body {
          background-color: #ffffff;
          border: 1px solid #e2e8f0;
          border-radius: 16px;
          padding: 16px 18px;
          box-shadow: 0 1px 3px rgba(15, 23, 42, 0.07);
        }
        notebook > header {
          background-color: #e2e8f0;
          border: 1px solid #d5deea;
          border-radius: 13px;
          padding: 4px;
        }
        notebook > header tab {
          border-radius: 9px;
          padding: 7px 14px;
          margin: 1px 3px;
          color: #475569;
          font-weight: 650;
        }
        notebook > header tab:checked {
          background-color: #ffffff;
          color: #1d4ed8;
          box-shadow: 0 1px 3px rgba(15, 23, 42, 0.12);
        }

        button { border-radius: 10px; padding: 7px 13px; font-weight: 600; }
        button:disabled { opacity: 0.55; }
        .listen-button {
          padding: 12px 18px;
          font-weight: 700;
          font-size: 15px;
          border-radius: 12px;
        }

        .status-pill {
          border-radius: 999px;
          padding: 5px 16px;
          font-weight: 700;
          font-size: 13px;
          border: 1px solid transparent;
        }
        .status-idle { background-color: #dbeafe; color: #1d4ed8; border-color: #bfdbfe; }
        .status-recording { background-color: #fee2e2; color: #b91c1c; border-color: #fecaca; }
        .status-transcribing { background-color: #fef3c7; color: #b45309; border-color: #fde68a; }
        .status-error { background-color: #f3e8ff; color: #7e22ce; border-color: #e9d5ff; }

        .live-badge {
          font-size: 11px;
          font-weight: 800;
          color: #ffffff;
          background-color: #2563eb;
          border-radius: 999px;
          padding: 2px 10px;
        }
        .partial-text {
          font-size: 15px;
          color: #0f172a;
          background-color: #eff6ff;
          border: 1px solid #bfdbfe;
          border-radius: 12px;
          padding: 10px 14px;
        }
        .partial-empty {
          background-color: #f8fafc;
          border-color: #e2e8f0;
          color: #94a3b8;
          font-style: italic;
        }

        .transcript { font-size: 16px; color: #0f172a; }
        .activity { font-size: 11px; color: #475569; }
        .error-text { color: #b91c1c; }
        .ok-text { color: #15803d; }
        .capture-preview { font-size: 16px; font-weight: 700; padding: 10px 0; }

        scrollbar { background-color: transparent; }
        scrollbar slider {
          background-color: #cbd5e1;
          border-radius: 999px;
          min-width: 8px;
          min-height: 8px;
        }
        scrollbar slider:hover { background-color: #94a3b8; }
        """
        provider = Gtk.CssProvider()
        with contextlib.suppress(Exception):
            # Gtk 4.22 deprecates load_from_data in favour of load_from_string.
            if hasattr(provider, "load_from_string"):
                provider.load_from_string(css)
            else:
                provider.load_from_data(css)
        display = Gdk.Display.get_default()
        if display is not None:
            with contextlib.suppress(Exception):
                Gtk.StyleContext.add_provider_for_display(
                    display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )

    # -- backend worker ------------------------------------------------------

    def start_backend(self) -> None:
        if self._worker_thread is not None:
            return
        self._worker_thread = threading.Thread(
            target=self._backend_worker, name="ne-asr-ui-backend", daemon=True
        )
        self._worker_thread.start()

    def _make_listener_factory(
        self, shortcuts: Mapping[str, Shortcut | None]
    ) -> Callable[[Callable[[str], None], Callable[[str], None]], Any]:
        snapshot = dict(shortcuts)

        def factory(on_action_down: Callable[[str], None], on_action_up: Callable[[str], None]) -> Any:
            return self._listener_builder(
                snapshot,
                on_action_down=on_action_down,
                on_action_up=on_action_up,
            )

        return factory

    def _backend_worker(self) -> None:
        client = (
            self._client_factory(self.port)
            if self._client_factory is not None
            else DaemonClient(port=self.port)
        )
        self._client = client
        owned = False
        process = None
        controller: InjectorController | None = None
        try:
            try:
                owned, process = self._ensure_daemon_fn(self.port, client=client)
            except Exception as exc:  # noqa: BLE001 - surfaced in UI
                self._post(self._on_daemon_failed, str(exc))
                return
            self._owned_daemon = owned
            self._daemon_process = process
            self._post(self._on_daemon_ready, owned)
            if self._closing:
                return
            try:
                injector = (
                    self._injector_factory()
                    if self._injector_factory is not None
                    else self._default_injector()
                )
            except Exception as exc:  # noqa: BLE001
                self._post(self._on_activity_line, f"Injection backend unavailable: {exc}")
                injector = _UnavailableInjector(str(exc))
            else:
                try:
                    available, reason = injector.is_available()
                except Exception as exc:  # noqa: BLE001
                    available, reason = False, str(exc)
                if not available:
                    self._post(
                        self._on_activity_line,
                        f"Injection backend unavailable: {reason}",
                    )
                    injector = _UnavailableInjector(reason)
            ptt = self._shortcuts.get(ACTION_PUSH_TO_TALK)
            controller = InjectorController(
                client=client,
                injector=injector,
                action_listener_factory=self._make_listener_factory(self._shortcuts),
                binding_name=ptt.text if ptt is not None else "unassigned",
                out=self._on_worker_line,
                on_state=self._on_worker_state,
                on_transcript=self._on_worker_transcript,
                on_partial=self._on_worker_partial,
                on_audio_level=self._on_worker_audio_level,
            )
            self._controller = controller
            controller.start(strict_hotkey=False)
            self._post(self._on_controller_ready, controller.listener_error)
            if self._closing:
                controller.request_stop("UI closed")
            controller.run()
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Backend worker failed")
            self._post(self._on_daemon_failed, f"{type(exc).__name__}: {exc}")
        finally:
            if controller is not None:
                if not owned and controller.state == STATE_RECORDING:
                    with contextlib.suppress(DaemonClientError):
                        client.request(
                            {"cmd": protocol.CMD_RECORD_STOP}, timeout=1.0
                        )
                controller.stop()
            if owned and process is not None:
                _stop_owned_daemon(client, process)
            elif owned:
                with contextlib.suppress(DaemonClientError):
                    client.shutdown(timeout=SHUTDOWN_TIMEOUT_S)

    @staticmethod
    def _default_injector() -> Any:
        from ne_asr.inject import create_injector

        return create_injector()

    # -- thread -> UI callbacks ---------------------------------------------

    def _post(self, callback: Callable[..., None], *args: Any) -> None:
        if self._closing:
            return
        GLib.idle_add(callback, *args)

    def _on_worker_line(self, line: str) -> None:
        self._post(self._append_activity_line, line)

    def _on_worker_state(self, state: str, message: str) -> None:
        self._post(self._apply_state, state, message)

    def _on_worker_transcript(
        self, text: str, language: str, duration_ms: int
    ) -> None:
        self._post(self._apply_transcript, text, language, duration_ms)

    def _on_worker_partial(
        self, text: str, language: str, duration_ms: int
    ) -> None:
        self._post(self._apply_partial, text, language, duration_ms)

    def _on_worker_audio_level(self, level: float) -> None:
        self._post(self._apply_audio_level, level)

    # -- UI update helpers ---------------------------------------------------

    def _append_activity_line(self, line: str) -> None:
        if Gtk is None:
            return
        stamp = time.strftime("%H:%M:%S")
        buffer = self.activity_view.get_buffer()
        buffer.insert(buffer.get_end_iter(), f"[{stamp}] {line}\n")
        if buffer.get_line_count() > 260:
            buffer.delete(buffer.get_start_iter(), buffer.get_iter_at_line(60))
        with contextlib.suppress(Exception):
            buffer.place_cursor(buffer.get_end_iter())
            self.activity_view.scroll_to_mark(
                buffer.get_insert(), 0.0, True, 0.0, 1.0
            )

    @staticmethod
    def _set_label_style(label: Any, css_class: str) -> None:
        for known in ("muted", "ok-text", "error-text"):
            label.remove_css_class(known)
        label.add_css_class(css_class)

    def _apply_state(self, state: str, message: str) -> None:
        if self._closing:
            return
        self._state = state
        if state == STATE_RECORDING:
            self._recording_started_at = time.monotonic()
        for known in (
            "status-idle",
            "status-recording",
            "status-transcribing",
            "status-error",
        ):
            self.status_pill.remove_css_class(known)
        pill_text = {
            STATE_IDLE: "Idle",
            STATE_RECORDING: "Recording",
            STATE_TRANSCRIBING: "Transcribing",
            STATE_ERROR: "Error",
        }.get(state, state.title())
        self.status_pill.set_text(pill_text)
        css_state = {
            STATE_IDLE: "status-idle",
            STATE_RECORDING: "status-recording",
            STATE_TRANSCRIBING: "status-transcribing",
            STATE_ERROR: "status-error",
        }.get(state, "status-idle")
        self.status_pill.add_css_class(css_state)
        detail_defaults = {
            STATE_IDLE: "Ready.",
            STATE_RECORDING: "Listening to the microphone…",
            STATE_TRANSCRIBING: "Transcribing; this can take several seconds on CPU.",
            STATE_ERROR: "Something went wrong; see Activity.",
        }
        self.status_detail_label.set_text(message or detail_defaults.get(state, state))
        self._update_hud(state)
        self._refresh_controls()

    def _update_hud(self, state: str) -> None:
        """Show the floating HUD while recording; hide it (returning focus) otherwise."""
        if state == STATE_RECORDING:
            # Reset the live line for a new recording, whether or not the
            # floating HUD is enabled.
            self._last_partial = ""
            self._set_partial_placeholder(recording=True)
        if self._hud is None:
            return
        try:
            if state == STATE_RECORDING:
                self._hud.show()
            else:
                # Hide as soon as recording ends: focus must be back in the
                # target app seconds before the transcript is pasted into it.
                self._hud.hide()
        except Exception:  # noqa: BLE001 - the HUD must never break the panel
            LOGGER.debug("HUD state update failed", exc_info=True)

    def _set_partial_placeholder(self, *, recording: bool) -> None:
        if self.partial_label is None:
            return
        text = (
            "Listening… live words appear here as you speak."
            if recording
            else "Live transcript appears here while you speak."
        )
        self.partial_label.set_text(text)
        self.partial_label.remove_css_class("partial-live")
        self.partial_label.add_css_class("partial-empty")

    def _apply_partial(self, text: str, language: str, duration_ms: int) -> None:
        """Show a realtime transcript update while the user is still speaking."""
        if self._closing:
            return
        display = (text or "").strip()
        self._last_partial = display
        if not display:
            return
        if self._hud is not None and self._hud.visible:
            self._hud.set_partial(display)
        if self.partial_label is not None:
            self.partial_label.set_text(display)
            self.partial_label.remove_css_class("partial-empty")
            self.partial_label.add_css_class("partial-live")

    def _apply_audio_level(self, level: float) -> None:
        if self._closing or self._state != STATE_RECORDING or self._hud is None:
            return
        signal_present = level >= 0.025
        waited = time.monotonic() - self._recording_started_at
        has_audio = signal_present or waited < 4.0
        self._hud.set_audio_level(level, has_audio=has_audio)
        if not has_audio:
            self._hud.set_status("NO INPUT · CHECK MIC / FOCUS")
        else:
            self._hud.set_status("Listening…")

    def _apply_transcript(
        self, text: str, language: str, duration_ms: int
    ) -> None:
        if self._closing:
            return
        self._last_transcript = text
        self._last_partial = ""
        self._set_partial_placeholder(recording=False)
        buffer = self.transcript_view.get_buffer()
        if text.strip():
            buffer.set_text(text)
            meta = f"Language: {language}"
            if duration_ms > 0:
                meta += f" · Speech: {duration_ms / 1000.0:.2f} s"
            self.transcript_meta_label.set_text(meta)
            self.copy_button.set_sensitive(True)
            self.clear_button.set_sensitive(True)
        else:
            buffer.set_text("")
            self.transcript_meta_label.set_text("No speech detected.")
            self.copy_button.set_sensitive(False)
            self.clear_button.set_sensitive(False)
            self._append_activity_line(
                "No speech detected. Check the selected microphone and speak clearly, then try again."
            )

    def _refresh_controls(self) -> None:
        idle = self._state == STATE_IDLE
        can_start = (
            not self._closing
            and self._controller_ready
            and self._mic_enabled
            and not self._mic_probing
            and idle
            and self._capture_dialog is None
        )
        can_stop = (
            not self._closing
            and self._controller_ready
            and self._state == STATE_RECORDING
            and self._capture_dialog is None
        )
        can_edit = (
            not self._closing
            and self._controller_ready
            and idle
            and self._capture_dialog is None
        )
        self.start_button.set_sensitive(can_start)
        self.stop_button.set_sensitive(can_stop)
        for button in self.shortcut_buttons.values():
            button.set_sensitive(can_edit)
        self.reset_shortcuts_button.set_sensitive(can_edit)
        self.retry_shortcuts_button.set_sensitive(can_edit)
        self.model_dropdown.set_sensitive(can_edit)
        self.mic_button.set_sensitive(
            not self._closing
            and not self._mic_probing
            and idle
            and self._capture_dialog is None
        )

    def _refresh_shortcut_labels(self) -> None:
        for action in SHORTCUT_ACTIONS:
            shortcut = self._shortcuts.get(action)
            label = self.shortcut_labels[action]
            label.set_text(shortcut.label if shortcut is not None else "Unassigned")
            label.set_tooltip_text(
                f"{ACTION_LABELS[action]}: "
                + (shortcut.text if shortcut is not None else "unassigned")
            )

    def _on_model_selected(self, dropdown: Any, *_args: Any) -> None:
        index = int(dropdown.get_selected())
        model_repo = "" if index <= 0 else self.model_options[index]
        if model_repo == self._settings.model_repo:
            return
        updated = Settings(
            shortcuts=dict(self._settings.shortcuts),
            model_repo=model_repo,
            version=self._settings.version,
        )
        try:
            save_settings(updated, path=self._settings_path)
        except SettingsError as exc:
            self.model_status_label.set_text(f"Could not save model choice: {exc}")
            self._set_label_style(self.model_status_label, "error-text")
            return
        self._settings = updated
        if model_repo:
            os.environ[config.ENV_MODEL_REPOS] = model_repo
        else:
            os.environ.pop(config.ENV_MODEL_REPOS, None)
        self.model_status_label.set_text(
            "Model preference saved. Restart the ASR service to use it."
        )
        self._set_label_style(self.model_status_label, "ok-text")
        self._append_activity_line(
            f"Speech model preference changed to {model_repo or 'automatic'}."
        )

    def _set_shortcuts_status(self, text: str, css_class: str) -> None:
        self.shortcuts_status_label.set_text(text)
        self._set_label_style(self.shortcuts_status_label, css_class)

    def _update_shortcuts_status(self) -> None:
        if self._closing:
            return
        if self._controller is None or not self._controller_ready:
            self._set_shortcuts_status(
                "Shortcuts start when the daemon is ready.", "muted"
            )
            return
        if self._controller.listener_error is not None:
            if self._controller.listener_fallback_active:
                text = (
                    "New shortcuts could not be applied; previous shortcuts "
                    f"are still active: {self._controller.listener_error}"
                )
            else:
                text = f"Shortcuts unavailable: {self._controller.listener_error}"
            self._set_shortcuts_status(text, "error-text")
            return
        try:
            backend = hotkey_backend_name()
        except Exception:
            backend = "evdev"
        self._set_shortcuts_status(f"Global shortcuts active ({backend}).", "ok-text")

    def _set_mic_status(self, text: str, css_class: str) -> None:
        self.mic_status_label.set_text(text)
        self._set_label_style(self.mic_status_label, css_class)

    # -- daemon/controller lifecycle callbacks --------------------------------

    def _on_daemon_ready(self, owned: bool) -> None:
        if self._closing:
            return
        self._daemon_ready = True
        log_hint = config.cache_root() / "daemon.log"
        if owned:
            text = (
                f"ASR daemon (127.0.0.1:{self.port}): ready "
                f"(auto-started; log: {log_hint})"
            )
            self._append_activity_line(
                f"Started asr-daemon on 127.0.0.1:{self.port} (log: {log_hint})"
            )
        else:
            text = (
                f"ASR daemon (127.0.0.1:{self.port}): ready "
                "(using already-running daemon)"
            )
            self._append_activity_line(
                f"Using already-running asr-daemon on 127.0.0.1:{self.port}"
            )
        self.daemon_status_label.set_text(text)

    def _on_daemon_failed(self, message: str) -> None:
        if self._closing:
            return
        self._daemon_ready = False
        self._controller_ready = False
        self.daemon_status_label.set_text(
            f"ASR daemon (127.0.0.1:{self.port}) failed: {message}"
        )
        self._append_activity_line(f"ASR daemon failed: {message}")
        self._apply_state(STATE_ERROR, "ASR daemon unavailable; see Activity.")

    def _on_controller_ready(self, listener_error: Exception | None) -> None:
        if self._closing:
            return
        self._controller_ready = True
        if listener_error is not None:
            self._append_activity_line(
                f"Global shortcuts unavailable: {listener_error}"
            )
        self._update_shortcuts_status()
        self._refresh_controls()

    def _on_activity_line(self, line: str) -> None:
        if self._closing:
            return
        self._append_activity_line(line)

    # -- microphone ----------------------------------------------------------

    def _on_mic_clicked(self, *_args: Any) -> None:
        if self._closing or self._mic_probing:
            return
        self._mic_probing = True
        self._refresh_controls()
        self._set_mic_status("Checking microphone access…", "muted")
        threading.Thread(
            target=self._mic_probe_worker, name="ne-asr-mic-probe", daemon=True
        ).start()

    def _mic_probe_worker(self) -> None:
        try:
            disabled = self._privacy_fn()
        except Exception:  # noqa: BLE001
            disabled = None
        if disabled is True:
            self._post(
                self._apply_mic_failure,
                "Microphone access is disabled in system privacy settings. Turn on "
                "Settings → Privacy & Security → Microphone (or click Open Privacy "
                "Settings), then try again.",
            )
            return
        try:
            probe = self._probe_fn()
        except Exception as exc:  # noqa: BLE001
            self._post(self._apply_mic_failure, f"Microphone check failed: {exc}")
            return
        if not probe.ok:
            self._post(
                self._apply_mic_failure,
                probe.error or "Could not access the microphone.",
            )
            return
        self._post(self._apply_mic_success, probe)

    def _apply_mic_success(self, probe: MicrophoneProbe) -> None:
        if self._closing:
            return
        self._mic_probing = False
        self._mic_enabled = True
        device = probe.device_name or "default input"
        index_text = (
            f" (index {probe.device_index})" if probe.device_index is not None else ""
        )
        self.mic_device_label.set_text(f"Device: {device}{index_text}")
        message = (
            f"Microphone access enabled — {device} ({probe.sample_rate} Hz, "
            f"captured {probe.frames} frames, level {probe.rms:.4f})."
        )
        if probe.rms < 0.001:
            message += " Input level is very low; check the mute switch or speak to test."
        self._set_mic_status(message, "ok-text")
        self._append_activity_line(f"Microphone access verified: {device}")
        self._refresh_controls()

    def _apply_mic_failure(self, message: str) -> None:
        if self._closing:
            return
        self._mic_probing = False
        self._mic_enabled = False
        self._set_mic_status(f"Microphone access failed: {message}", "error-text")
        self._append_activity_line(f"Microphone access failed: {message}")
        self._refresh_controls()

    def _on_open_privacy_settings(self, *_args: Any) -> None:
        candidates: list[list[str]] = []
        if shutil.which("gnome-control-center"):
            candidates.append(["gnome-control-center", "privacy"])
        if shutil.which("xdg-open"):
            candidates.append(["xdg-open", "settings://privacy"])
        for command in candidates:
            try:
                subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._append_activity_line(
                    f"Opened microphone privacy settings ({' '.join(command)})."
                )
                return
            except OSError:
                continue
        self._append_activity_line(
            "Could not open settings automatically. Open Settings → Privacy & "
            "Security → Microphone manually."
        )

    # -- listening buttons / transcript ---------------------------------------

    def _on_start_clicked(self, *_args: Any) -> None:
        if self._closing or not self._controller_ready or self._controller is None:
            return
        self._controller.request_start()

    def _on_stop_clicked(self, *_args: Any) -> None:
        if self._closing or not self._controller_ready or self._controller is None:
            return
        self._controller.request_stop_listening(inject=False)

    def _restore_copy_label(self) -> bool:
        if not self._closing:
            with contextlib.suppress(Exception):
                self.copy_button.set_label("Copy")
        return False

    def _on_copy_clicked(self, *_args: Any) -> None:
        if not self._last_transcript:
            return
        with contextlib.suppress(Exception):
            clipboard = Gdk.Display.get_default().get_clipboard()
            clipboard.set(self._last_transcript)
            self._append_activity_line("Transcript copied to clipboard.")
            self.copy_button.set_label("Copied")
            GLib.timeout_add(1200, self._restore_copy_label)

    def _on_clear_transcript_clicked(self, *_args: Any) -> None:
        self._last_transcript = ""
        self.transcript_view.get_buffer().set_text("")
        self.transcript_meta_label.set_text("No transcript yet")
        self.copy_button.set_sensitive(False)
        self.clear_button.set_sensitive(False)

    # -- shortcut editing ------------------------------------------------------

    def _begin_capture(self, action: str) -> None:
        if (
            self._closing
            or self._capture_dialog is not None
            or not self._controller_ready
            or self._state != STATE_IDLE
        ):
            return
        if self._controller is not None and self._controller_ready:
            self._controller.suspend_listener()
            self._set_shortcuts_status(
                "Shortcuts paused while recording a new shortcut…", "muted"
            )
        else:
            self._set_shortcuts_status(
                "Shortcuts unavailable right now; the change applies when they start.",
                "muted",
            )

        def validator(candidate: Shortcut | None) -> str | None:
            texts = dict(self._settings.shortcuts)
            texts[action] = candidate.text if candidate is not None else ""
            try:
                validate_shortcut_map(texts, fill_defaults=True)
            except ShortcutError as exc:
                return str(exc)
            return None

        dialog = _ShortcutCaptureDialog(
            parent=self,
            action=action,
            validator=validator,
            on_done=lambda result: self._on_capture_result(action, result),
        )
        self._capture_dialog = dialog
        self._refresh_controls()
        dialog.present()
        with contextlib.suppress(Exception):
            dialog.cancel_button.grab_focus()

    def _on_capture_result(self, action: str, result: Any) -> None:
        self._capture_dialog = None
        self._refresh_controls()
        if self._closing:
            return
        if result is CAPTURE_CANCELLED:
            self._append_activity_line(
                f"Shortcut change for {ACTION_LABELS[action]} cancelled."
            )
            self._resume_listener_after_capture()
            return
        shortcut: Shortcut | None = result
        texts = dict(self._settings.shortcuts)
        texts[action] = shortcut.text if shortcut is not None else ""
        try:
            validated = validate_shortcut_map(texts, fill_defaults=True)
            new_settings = Settings(
                shortcuts=shortcut_map_to_texts(validated),
                model_repo=self._settings.model_repo,
                version=self._settings.version,
            )
            save_settings(new_settings, path=self._settings_path)
        except (ShortcutError, SettingsError) as exc:
            self._append_activity_line(f"Shortcut not changed: {exc}")
            # Resume the old shortcuts first (this refreshes the status), then
            # surface the save error so it is not overwritten by the resume.
            self._resume_listener_after_capture()
            self._set_shortcuts_status(f"Could not save shortcut: {exc}", "error-text")
            return
        self._settings = new_settings
        self._settings_error = None
        try:
            self._shortcuts = effective_shortcut_bindings(self._settings)
        except SettingsError as exc:
            self._shortcuts = validate_shortcut_map(
                self._settings.shortcuts, fill_defaults=True
            )
            self._append_activity_line(f"Warning: {exc}")
        self._refresh_shortcut_labels()
        self._append_activity_line(
            f"{ACTION_LABELS[action]} shortcut set to "
            f"{shortcut.label if shortcut is not None else 'Unassigned'}."
        )
        self._refresh_controls()
        self._apply_shortcuts_to_listener()

    def _resume_listener_after_capture(self) -> None:
        if self._controller is not None and self._controller_ready:
            self._controller.restart_listener(None, strict=False)
        self._update_shortcuts_status()

    def _apply_shortcuts_to_listener(self) -> None:
        if self._controller is not None and self._controller_ready:
            self._controller.restart_listener(
                self._make_listener_factory(self._shortcuts), strict=False
            )
            if self._controller.listener_error is not None:
                if self._controller.listener_fallback_active:
                    message = (
                        "New shortcuts could not be applied; previous shortcuts "
                        f"remain active: {self._controller.listener_error}"
                    )
                else:
                    message = (
                        f"Shortcut listener unavailable: {self._controller.listener_error}"
                    )
                self._append_activity_line(message)
        self._update_shortcuts_status()

    def _on_reset_shortcuts_clicked(self, *_args: Any) -> None:
        if (
            self._closing
            or self._capture_dialog is not None
            or not self._controller_ready
            or self._state != STATE_IDLE
        ):
            return
        defaults = Settings.defaults()
        try:
            save_settings(defaults, path=self._settings_path)
        except (ShortcutError, SettingsError) as exc:
            self._set_shortcuts_status(f"Could not reset shortcuts: {exc}", "error-text")
            self._append_activity_line(f"Could not reset shortcuts: {exc}")
            return
        self._settings = defaults
        self.model_dropdown.set_selected(0)
        self.model_status_label.set_text("Using automatic model selection.")
        self._settings_error = None
        try:
            self._shortcuts = effective_shortcut_bindings(self._settings)
        except SettingsError as exc:
            self._shortcuts = validate_shortcut_map(
                self._settings.shortcuts, fill_defaults=True
            )
            self._append_activity_line(f"Warning: {exc}")
        self._refresh_shortcut_labels()
        self._append_activity_line("Shortcuts reset to defaults.")
        self._apply_shortcuts_to_listener()

    def _on_retry_shortcuts_clicked(self, *_args: Any) -> None:
        if (
            self._closing
            or self._capture_dialog is not None
            or self._controller is None
            or not self._controller_ready
            or self._state != STATE_IDLE
        ):
            return
        self._controller.restart_listener(None, strict=False)
        self._update_shortcuts_status()

    # -- shutdown --------------------------------------------------------------

    def notify_signal(self) -> None:
        self._signal_received = True

    def _on_close_request(self, *_args: Any) -> bool:
        if self._closing:
            return True
        self._closing = True
        if self._capture_dialog is not None:
            dialog, self._capture_dialog = self._capture_dialog, None
            with contextlib.suppress(Exception):
                dialog.cancel()
        if self._hud is not None:
            hud, self._hud = self._hud, None
            with contextlib.suppress(Exception):
                hud.destroy()
        self.start_button.set_sensitive(False)
        self.stop_button.set_sensitive(False)
        self.status_detail_label.set_text("Shutting down…")
        if self._controller is not None:
            self._controller.request_stop("UI closed")
        if self._worker_thread is not None and self._worker_thread.is_alive():
            GLib.timeout_add(80, self._poll_worker_shutdown)
        else:
            self._quit_app()
        return True

    def _poll_worker_shutdown(self) -> bool:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return True
        self._quit_app()
        return False

    def _quit_app(self) -> None:
        application = self.get_application()
        if application is not None:
            application.quit()


# ---------------------------------------------------------------------------
# Gtk.Application and CLI
# ---------------------------------------------------------------------------


class NEASRApplication(Gtk.Application if Gtk is not None else object):  # type: ignore[misc]
    def __init__(
        self,
        *,
        port: int,
        verbose: bool = False,
        settings_path: Path | None = None,
        ensure_daemon_fn: Callable[..., Any] = ensure_daemon,
        injector_factory: Callable[[], Any] | None = None,
        probe_fn: Callable[[], MicrophoneProbe] = probe_microphone,
        privacy_fn: Callable[[], bool | None] = microphone_disabled_by_os,
        listener_builder: Callable[..., Any] = create_action_listener,
        auto_start: bool = True,
        client_factory: Callable[[int], Any] | None = None,
        hud_enabled: bool | None = None,
    ) -> None:
        super().__init__(
            application_id="dev.neasr.Dictation",
            flags=Gio.ApplicationFlags.NON_UNIQUE,
        )
        self.port = port
        self.verbose = verbose
        self.settings_path = settings_path
        self._window_options = {
            "ensure_daemon_fn": ensure_daemon_fn,
            "injector_factory": injector_factory,
            "probe_fn": probe_fn,
            "privacy_fn": privacy_fn,
            "listener_builder": listener_builder,
            "auto_start": auto_start,
            "client_factory": client_factory,
            "hud_enabled": hud_enabled,
        }
        self.window: DictationWindow | None = None
        self._signal_flag = False
        self.connect("activate", self._on_activate)

    def _on_activate(self, _app: Any) -> None:
        if self.window is not None:
            self.window.present()
            return
        self.window = DictationWindow(
            self,
            port=self.port,
            settings_path=self.settings_path,
            **self._window_options,
        )
        self.window.present()
        self._install_signal_handlers()

    def _install_signal_handlers(self) -> None:
        def handler(_signum: int, _frame: Any) -> None:
            self._signal_flag = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, handler)
        GLib.timeout_add(150, self._tick_signals)

    def _tick_signals(self) -> bool:
        if self._signal_flag and self.window is not None and not self.window._closing:
            self.window.close()
        return True


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ne-asr-ui",
        description=(
            "GTK4 control panel for ne-asr: enable microphone access, "
            "start/stop listening, view transcripts and configure global shortcuts."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="TCP port of asr-daemon on 127.0.0.1 (default: $NE_ASR_PORT or 8765).",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if GTK_IMPORT_ERROR is not None:
        print(
            "error: the ne-asr UI needs GTK4 Python bindings (PyGObject) and "
            f"GTK 4.0 ({GTK_IMPORT_ERROR}). Fix on Ubuntu/Debian:\n"
            "  sudo apt install -y python3-gi gir1.2-gtk-4.0\n"
            "Then re-run: scripts/run_ui.sh",
            file=sys.stderr,
        )
        return 2
    try:
        port = args.port if args.port is not None else server_port()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not 1 <= port <= 65535:
        print(f"error: port must be between 1 and 65535, got {port}.", file=sys.stderr)
        return 2
    app = NEASRApplication(port=port, verbose=args.verbose)
    return int(app.run([]))


if __name__ == "__main__":
    raise SystemExit(main())
