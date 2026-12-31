"""Tests for persistent shortcut settings (~/.config/ne-asr/settings.json)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ne_asr.config import ENV_HOTKEY
from ne_asr.settings import (
    SETTINGS_VERSION,
    Settings,
    SettingsError,
    config_root,
    effective_shortcut_bindings,
    load_settings,
    save_settings,
    settings_path,
    validate_settings,
)
from ne_asr.shortcuts import (
    ACTION_PUSH_TO_TALK,
    ACTION_START_LISTENING,
    ACTION_STOP_LISTENING,
    ACTION_TOGGLE_LISTENING,
    DEFAULT_SHORTCUT_TEXTS,
    parse_shortcut,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_settings_path_linux_default_and_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    assert config_root({}, platform="linux") == tmp_path / "home" / ".config" / "ne-asr"
    assert (
        settings_path({}, platform="linux")
        == tmp_path / "home" / ".config" / "ne-asr" / "settings.json"
    )
    xdg = tmp_path / "xdg-config"
    assert config_root({"XDG_CONFIG_HOME": str(xdg)}, platform="linux") == xdg / "ne-asr"
    assert settings_path({"XDG_CONFIG_HOME": str(xdg)}, platform="linux") == (
        xdg / "ne-asr" / "settings.json"
    )
    # Empty environment values fall back to defaults.
    assert settings_path({"XDG_CONFIG_HOME": "  "}, platform="linux") == (
        tmp_path / "home" / ".config" / "ne-asr" / "settings.json"
    )


def test_settings_path_windows_uses_appdata(tmp_path: Path) -> None:
    env = {"APPDATA": str(tmp_path / "Roaming")}
    assert settings_path(env, platform="win32") == (
        tmp_path / "Roaming" / "ne-asr" / "settings.json"
    )


def test_load_settings_missing_file_returns_defaults(tmp_path: Path) -> None:
    settings = load_settings(path=tmp_path / "missing" / "settings.json")
    assert settings == Settings.defaults()
    assert settings.shortcuts == DEFAULT_SHORTCUT_TEXTS
    assert settings.version == SETTINGS_VERSION


def test_save_and_load_round_trip_is_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "nested" / "settings.json"
    saved = save_settings(
        Settings(
            shortcuts={
                ACTION_PUSH_TO_TALK: "Alt_Gr",
                ACTION_TOGGLE_LISTENING: "Space+Alt+Ctrl",
                ACTION_START_LISTENING: "F8",
                ACTION_STOP_LISTENING: "",
            }
        ),
        path=path,
    )
    assert saved == path
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw == {
        "version": 1,
        "shortcuts": {
            "push_to_talk": "right_alt",
            "toggle_listening": "ctrl+alt+space",
            "start_listening": "f8",
            "stop_listening": "",
        },
    }
    loaded = load_settings(path=path)
    assert loaded.shortcuts == raw["shortcuts"]
    assert loaded.version == 1
    # No temp files are left behind.
    assert [entry.name for entry in path.parent.iterdir()] == ["settings.json"]


def test_save_settings_atomic_replace_failure_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"shortcuts": {}}', encoding="utf-8")

    def failing_replace(src: str, dst: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", failing_replace)
    with pytest.raises(SettingsError) as excinfo:
        save_settings(Settings.defaults(), path=path)
    assert "Could not save settings" in str(excinfo.value)
    assert "disk full" in str(excinfo.value)
    assert path.read_text(encoding="utf-8") == '{"shortcuts": {}}'
    assert [entry.name for entry in tmp_path.iterdir()] == ["settings.json"]


def test_load_settings_partial_file_fills_missing_defaults(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write_json(path, {"version": 1, "shortcuts": {"start_listening": "F8"}})
    settings = load_settings(path=path)
    assert settings.shortcuts == {
        "push_to_talk": "right_alt",
        "toggle_listening": "ctrl+alt+space",
        "start_listening": "f8",
        "stop_listening": "f10",
    }


def test_load_settings_allows_explicit_unassigned(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write_json(path, {"shortcuts": {"push_to_talk": "", "stop_listening": None}})
    settings = load_settings(path=path)
    assert settings.shortcuts[ACTION_PUSH_TO_TALK] == ""
    assert settings.shortcuts[ACTION_STOP_LISTENING] == ""
    assert settings.shortcuts[ACTION_START_LISTENING] == "f9"


def test_load_settings_empty_file_has_actionable_error(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("   \n", encoding="utf-8")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(path=path)
    message = str(excinfo.value)
    assert str(path) in message
    assert "empty" in message
    assert "Delete it" in message


def test_load_settings_invalid_json_reports_position(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"shortcuts": {"push_to_talk": "right_alt",}}', encoding="utf-8")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(path=path)
    message = str(excinfo.value)
    assert str(path) in message
    assert "not valid JSON" in message
    assert "line 1" in message


def test_load_settings_rejects_non_object_json(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("[]\n", encoding="utf-8")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(path=path)
    assert str(path) in str(excinfo.value)
    assert "must contain a JSON object" in str(excinfo.value)


def test_load_settings_rejects_non_object_shortcuts(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write_json(path, {"shortcuts": ["f9"]})
    with pytest.raises(SettingsError) as excinfo:
        load_settings(path=path)
    message = str(excinfo.value)
    assert str(path) in message
    assert "'shortcuts' must be a JSON object" in message


def test_load_settings_rejects_unknown_shortcut_action(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    _write_json(path, {"shortcuts": {"quit": "f12"}})
    with pytest.raises(SettingsError) as excinfo:
        load_settings(path=path)
    message = str(excinfo.value)
    assert str(path) in message
    assert "unknown shortcut action" in message
    assert "quit" in message
    assert "start_listening" in message


def test_load_settings_reports_invalid_and_conflicting_shortcuts(
    tmp_path: Path,
) -> None:
    bad = tmp_path / "bad.json"
    _write_json(bad, {"shortcuts": {"push_to_talk": "a"}})
    with pytest.raises(SettingsError) as excinfo:
        load_settings(path=bad)
    message = str(excinfo.value)
    assert str(bad) in message
    assert "cannot be used alone" in message

    conflict = tmp_path / "conflict.json"
    _write_json(
        conflict,
        {"shortcuts": {"start_listening": "f9", "stop_listening": "F9"}},
    )
    with pytest.raises(SettingsError) as excinfo:
        load_settings(path=conflict)
    message = str(excinfo.value)
    assert str(conflict) in message
    assert "assigned to both" in message

    bad_type = tmp_path / "bad_type.json"
    _write_json(bad_type, {"shortcuts": {"push_to_talk": 12}})
    with pytest.raises(SettingsError, match="must be a string"):
        load_settings(path=bad_type)


def test_load_settings_directory_gives_settings_error(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.mkdir()
    with pytest.raises(SettingsError, match="Could not read settings file"):
        load_settings(path=path)


def test_validate_settings_normalizes_and_validates() -> None:
    normalized = validate_settings(
        Settings(
            shortcuts={
                ACTION_PUSH_TO_TALK: "Alt_Gr",
                ACTION_TOGGLE_LISTENING: "ctrl+alt+space",
                ACTION_START_LISTENING: "f9",
                ACTION_STOP_LISTENING: "",
            },
            version=SETTINGS_VERSION,
        )
    )
    assert normalized.shortcuts[ACTION_PUSH_TO_TALK] == "right_alt"
    assert normalized.shortcuts[ACTION_STOP_LISTENING] == ""


def test_effective_bindings_apply_env_override() -> None:
    settings = Settings.defaults()
    effective = effective_shortcut_bindings(settings, env={})
    assert effective[ACTION_PUSH_TO_TALK] == parse_shortcut("right_alt")
    assert effective[ACTION_TOGGLE_LISTENING] == parse_shortcut("ctrl+alt+space")

    overridden = effective_shortcut_bindings(
        settings, env={ENV_HOTKEY: "ctrl+shift+space"}
    )
    assert overridden[ACTION_PUSH_TO_TALK] == parse_shortcut("ctrl+shift+space")
    # The Settings object itself is not mutated.
    assert settings.shortcuts[ACTION_PUSH_TO_TALK] == "right_alt"


def test_effective_bindings_ignore_blank_env_override() -> None:
    for blank in ("", "   "):
        effective = effective_shortcut_bindings(
            Settings.defaults(), env={ENV_HOTKEY: blank}
        )
        assert effective[ACTION_PUSH_TO_TALK] == parse_shortcut("right_alt")


def test_effective_bindings_unassigned_and_invalid_env_override() -> None:
    settings = Settings(
        shortcuts={
            **DEFAULT_SHORTCUT_TEXTS,
            ACTION_PUSH_TO_TALK: "",
        }
    )
    effective = effective_shortcut_bindings(settings, env={})
    assert effective[ACTION_PUSH_TO_TALK] is None

    with pytest.raises(SettingsError) as excinfo:
        effective_shortcut_bindings(settings, env={ENV_HOTKEY: "not_a_key"})
    message = str(excinfo.value)
    assert ENV_HOTKEY in message
    assert "not_a_key" in message

    # Override colliding with another configured action is rejected loudly.
    with pytest.raises(SettingsError) as excinfo:
        effective_shortcut_bindings(settings, env={ENV_HOTKEY: "f9"})
    message = str(excinfo.value)
    assert ENV_HOTKEY in message
    assert "conflicts" in message

    # Override that is a strict subset of another binding is also a conflict.
    with pytest.raises(SettingsError) as excinfo:
        effective_shortcut_bindings(settings, env={ENV_HOTKEY: "ctrl+alt"})
    assert "Invalid shortcut" in str(excinfo.value) or "conflicts" in str(
        excinfo.value
    )


def test_effective_bindings_wrap_invalid_settings() -> None:
    with pytest.raises(SettingsError, match="Invalid shortcut settings"):
        effective_shortcut_bindings(
            Settings(shortcuts={**DEFAULT_SHORTCUT_TEXTS, "start_listening": "a"}),
            env={},
        )
