"""Persistent user settings for ne-asr (shortcut bindings).

Settings live in ``~/.config/ne-asr/settings.json`` on Linux (honoring
``XDG_CONFIG_HOME``) and in ``%APPDATA%\\ne-asr\\settings.json`` on Windows.
The file is human-editable JSON::

    {
      "version": 1,
      "shortcuts": {
        "push_to_talk": "right_alt",
        "toggle_listening": "ctrl+alt+space",
        "start_listening": "f9",
        "stop_listening": "f10"
      }
    }

Set an action to ``""`` to leave it unassigned. Shortcut conflicts and
invalid key names are reported with the settings file path and the offending
action, instead of silently falling back. ``NE_ASR_HOTKEY`` continues to
override ``push_to_talk`` at runtime for backwards compatibility.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from ne_asr.config import APP_NAME, ConfigError, ENV_HOTKEY
from ne_asr.shortcuts import (
    ACTION_PUSH_TO_TALK,
    DEFAULT_SHORTCUT_TEXTS,
    SHORTCUT_ACTIONS,
    Shortcut,
    ShortcutError,
    parse_shortcut,
    shortcut_map_to_texts,
    validate_shortcut_map,
)

SETTINGS_VERSION = 1
SETTINGS_FILENAME = "settings.json"


class SettingsError(RuntimeError):
    """Settings file could not be read, parsed, or validated."""


@dataclass
class Settings:
    """User-editable global shortcuts and transcription model preference."""

    shortcuts: dict[str, str] = field(
        default_factory=lambda: dict(DEFAULT_SHORTCUT_TEXTS)
    )
    model_repo: str = ""
    version: int = SETTINGS_VERSION

    @classmethod
    def defaults(cls) -> "Settings":
        return cls()


def config_root(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> Path:
    env = os.environ if env is None else env
    plat = sys.platform if platform is None else platform
    if plat.startswith("win"):
        base = (env.get("APPDATA") or "").strip()
        root = Path(base) if base else Path.home() / "AppData" / "Roaming"
        return root / APP_NAME
    xdg = (env.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / APP_NAME


def settings_path(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> Path:
    return config_root(env, platform) / SETTINGS_FILENAME


def _settings_from_mapping(data: Mapping[str, object], *, source: str) -> Settings:
    raw_shortcuts = data.get("shortcuts", {})
    if not isinstance(raw_shortcuts, dict):
        raise SettingsError(
            f"{source}: 'shortcuts' must be a JSON object mapping action "
            "names to shortcut strings."
        )
    unknown_actions = sorted(set(raw_shortcuts) - set(SHORTCUT_ACTIONS))
    if unknown_actions:
        raise SettingsError(
            f"{source}: unknown shortcut action(s): {', '.join(unknown_actions)}. "
            f"Supported actions: {', '.join(SHORTCUT_ACTIONS)}."
        )
    merged: dict[str, object] = {}
    for action in SHORTCUT_ACTIONS:
        if action in raw_shortcuts:
            merged[action] = raw_shortcuts[action]
        else:
            merged[action] = DEFAULT_SHORTCUT_TEXTS[action]
    try:
        validated = validate_shortcut_map(merged, fill_defaults=True)
    except ShortcutError as exc:
        raise SettingsError(f"{source}: {exc}") from exc
    version = data.get("version", SETTINGS_VERSION)
    if not isinstance(version, int):
        version = SETTINGS_VERSION
    model_repo = data.get("model_repo", "")
    if not isinstance(model_repo, str):
        raise SettingsError(f"{source}: 'model_repo' must be a string.")
    return Settings(
        shortcuts=shortcut_map_to_texts(validated),
        model_repo=model_repo.strip(),
        version=version,
    )


def load_settings(
    *,
    path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Load settings; returns defaults when the file does not exist yet.

    Raises :class:`SettingsError` with the file path when the file is
    unreadable, malformed, or contains invalid/conflicting shortcuts.
    """
    resolved = Path(path) if path is not None else settings_path(env)
    if not resolved.exists():
        return Settings.defaults()
    try:
        text = resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise SettingsError(f"Could not read settings file {resolved}: {exc}") from exc
    if not text.strip():
        raise SettingsError(
            f"Settings file {resolved} is empty. Delete it to restore defaults "
            "or add a JSON object with a 'shortcuts' mapping."
        )
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SettingsError(
            f"Settings file {resolved} is not valid JSON: {exc.msg} "
            f"(line {exc.lineno}, column {exc.colno})."
        ) from exc
    if not isinstance(data, dict):
        raise SettingsError(
            f"Settings file {resolved} must contain a JSON object, got "
            f"{type(data).__name__}."
        )
    return _settings_from_mapping(data, source=f"Settings file {resolved}")


def validate_settings(settings: Settings) -> Settings:
    """Validate settings and return a normalized copy."""
    validated = validate_shortcut_map(settings.shortcuts, fill_defaults=True)
    return Settings(
        shortcuts=shortcut_map_to_texts(validated),
        model_repo=settings.model_repo.strip(),
        version=settings.version if isinstance(settings.version, int) else SETTINGS_VERSION,
    )


def save_settings(
    settings: Settings,
    *,
    path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Validate and atomically write settings; returns the written path."""
    resolved = Path(path) if path is not None else settings_path(env)
    normalized = validate_settings(settings)
    payload = {
        "version": normalized.version,
        "shortcuts": dict(normalized.shortcuts),
        "model_repo": normalized.model_repo,
    }
    encoded = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    resolved.parent.mkdir(parents=True, exist_ok=True)
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=str(resolved.parent),
            prefix=f".{resolved.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_name = handle.name
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, resolved)
        temp_name = None
    except OSError as exc:
        raise SettingsError(f"Could not save settings to {resolved}: {exc}") from exc
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
    return resolved


def effective_shortcut_bindings(
    settings: Settings,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Shortcut | None]:
    """Return validated shortcuts with runtime environment overrides applied.

    ``NE_ASR_HOTKEY`` (legacy) overrides ``push_to_talk`` when non-empty.
    """
    env_map = os.environ if env is None else env
    try:
        validated = validate_shortcut_map(settings.shortcuts, fill_defaults=True)
    except ShortcutError as exc:
        raise SettingsError(f"Invalid shortcut settings: {exc}") from exc
    override = (env_map.get(ENV_HOTKEY) or "").strip()
    if override:
        try:
            shortcut = parse_shortcut(override)
        except ConfigError as exc:
            raise SettingsError(
                f"{ENV_HOTKEY}={override!r} is invalid: {exc}"
            ) from exc
        # Validate again in case the env override collides with another action.
        candidate = dict(validated)
        candidate[ACTION_PUSH_TO_TALK] = shortcut
        try:
            validated = validate_shortcut_map(candidate, fill_defaults=True)
        except ShortcutError as exc:
            raise SettingsError(
                f"{ENV_HOTKEY}={override!r} conflicts with another shortcut: {exc}"
            ) from exc
    return validated


__all__ = [
    "SETTINGS_FILENAME",
    "SETTINGS_VERSION",
    "Settings",
    "SettingsError",
    "config_root",
    "effective_shortcut_bindings",
    "load_settings",
    "save_settings",
    "settings_path",
    "validate_settings",
]
