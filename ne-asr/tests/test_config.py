"""Tests for paths, port, and hotkey configuration."""

from __future__ import annotations

from pathlib import Path

import pytest

from ne_asr import config
from ne_asr.config import (
    ConfigError,
    cache_root,
    hotkey_binding,
    model_cache_dir,
    server_port,
)


def test_default_port() -> None:
    assert config.DEFAULT_PORT == 8765
    assert server_port({}) == 8765


def test_port_override_and_validation() -> None:
    assert server_port({config.ENV_PORT: "9000"}) == 9000
    for bad in ("abc", "0", "65536", "-1", "80.5"):
        with pytest.raises(ConfigError) as excinfo:
            server_port({config.ENV_PORT: bad})
        assert config.ENV_PORT in str(excinfo.value)


def test_hotkey_default_is_right_alt() -> None:
    binding = hotkey_binding({})
    assert binding.name == "right_alt"
    assert binding.pynput_key == "alt_r"
    assert binding.evdev_name == "KEY_RIGHTALT"
    assert binding.evdev_code == 100


def test_hotkey_unknown_value_fails_with_supported_list() -> None:
    with pytest.raises(ConfigError) as excinfo:
        hotkey_binding({config.ENV_HOTKEY: "caps_lock"})
    message = str(excinfo.value)
    assert "caps_lock" in message
    assert "right_alt" in message


def test_cache_root_linux_defaults_and_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    assert cache_root(env={}, platform="linux") == tmp_path / "home" / ".cache" / "ne-asr"
    assert (
        cache_root(env={"XDG_CACHE_HOME": str(tmp_path / "xdg")}, platform="linux")
        == tmp_path / "xdg" / "ne-asr"
    )
    assert (
        model_cache_dir(env={}, platform="linux")
        == tmp_path / "home" / ".cache" / "ne-asr" / "models"
    )


def test_cache_root_windows_localappdata(tmp_path: Path) -> None:
    env = {"LOCALAPPDATA": str(tmp_path / "AppData" / "Local")}
    assert cache_root(env=env, platform="win32") == tmp_path / "AppData" / "Local" / "ne-asr"


def test_cache_root_env_override(tmp_path: Path) -> None:
    override = tmp_path / "custom-cache"
    assert (
        cache_root(env={config.ENV_CACHE_DIR: str(override)}, platform="linux")
        == override
    )
