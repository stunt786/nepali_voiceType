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


# ---------------------------------------------------------------------------
# Live partials, floating HUD, and insertion toggles
# ---------------------------------------------------------------------------


def test_feature_toggles_default_on_and_honor_env() -> None:
    assert config.partials_enabled({}) is True
    assert config.hud_enabled({}) is True
    assert config.insert_enabled({}) is True

    for false_value in ("0", "false", "no", "off", ""):
        assert config.partials_enabled({config.ENV_PARTIALS: false_value}) is False
        assert config.hud_enabled({config.ENV_HUD: false_value}) is False
        assert config.insert_enabled({config.ENV_INSERT: false_value}) is False

    for true_value in ("1", "true", "yes", "on"):
        assert config.partials_enabled({config.ENV_PARTIALS: true_value}) is True
        assert config.hud_enabled({config.ENV_HUD: true_value}) is True
        assert config.insert_enabled({config.ENV_INSERT: true_value}) is True


def test_partial_interval_and_max_seconds_defaults_and_clamping() -> None:
    assert config.partial_interval_seconds({}) == 1.5
    assert config.partial_max_seconds({}) == 15.0

    assert config.partial_interval_seconds({config.ENV_PARTIAL_INTERVAL: "0.5"}) == 0.5
    assert config.partial_max_seconds({config.ENV_PARTIAL_MAX_S: "30"}) == 30.0

    # Out-of-range values are clamped, invalid values fall back to the default.
    assert (
        config.partial_interval_seconds({config.ENV_PARTIAL_INTERVAL: "999"}) == 30.0
    )
    assert config.partial_interval_seconds({config.ENV_PARTIAL_INTERVAL: "0.01"}) == 0.2
    assert config.partial_max_seconds({config.ENV_PARTIAL_MAX_S: "0"}) == 1.0
    assert config.partial_max_seconds({config.ENV_PARTIAL_MAX_S: "soon"}) == 15.0


def test_configured_partial_model_repos_default_and_override() -> None:
    assert config.configured_partial_model_repos({}) == (
        "sparshrestha/finetuned-whisper-small-nepali-ct2",
    )
    assert config.configured_partial_model_repos(
        {config.ENV_PARTIAL_MODEL_REPOS: " a/b , c/d ,"}
    ) == ("a/b", "c/d")


def _make_fake_model_dir(parent: Path) -> Path:
    model_dir = parent / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "model.bin").write_bytes(b"\x00")
    (model_dir / "tokenizer.json").write_text("{}")
    return model_dir


def test_resolve_partial_model_uses_explicit_local_path(tmp_path: Path) -> None:
    model_dir = _make_fake_model_dir(tmp_path)
    resolution = config.resolve_partial_model(
        env={config.ENV_PARTIAL_MODEL_PATH: str(model_dir)}
    )
    assert resolution is not None
    assert resolution.path == model_dir.resolve()
    assert resolution.source == "env"


def test_resolve_partial_model_returns_none_for_unusable_path(tmp_path: Path) -> None:
    # Missing directory and incomplete model dir both resolve to None (never raise).
    assert (
        config.resolve_partial_model(
            env={config.ENV_PARTIAL_MODEL_PATH: str(tmp_path / "nope")}
        )
        is None
    )
    incomplete = tmp_path / "incomplete"
    incomplete.mkdir()
    assert (
        config.resolve_partial_model(
            env={config.ENV_PARTIAL_MODEL_PATH: str(incomplete)}
        )
        is None
    )


def test_resolve_partial_model_never_downloads_and_ignores_primary_env(
    tmp_path: Path,
) -> None:
    # A primary-model path env var must NOT be used for live partials: the
    # primary model is the slow, high-accuracy one.
    primary_dir = _make_fake_model_dir(tmp_path / "primary")
    calls: list[tuple[str, Path, bool]] = []

    def downloader(repo_id: str, cache_dir: Path, offline: bool) -> str:
        calls.append((repo_id, cache_dir, offline))
        raise config.ModelResolutionError("not cached in this test")

    resolution = config.resolve_partial_model(
        env={
            config.ENV_MODEL_PATH: str(primary_dir),
            config.ENV_PARTIAL_MODEL_REPOS: "fast/model",
        },
        cache_dir=tmp_path / "cache",
        downloader=downloader,
    )
    assert resolution is None  # no cached partial model -> caller falls back
    # The downloader ran against the partial repo list, never on the primary
    # model path.
    assert [repo for repo, _cache, _offline in calls] == ["fast/model"]
    assert all(cache == tmp_path / "cache" for _repo, cache, _offline in calls)


def test_resolve_partial_model_default_downloader_is_local_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without an explicit downloader, resolution must go through the
    # local-only downloader so partials never hit the network.
    seen: list[tuple[str, Path, bool]] = []

    def fake_local_only(repo_id: str, cache_dir: Path, offline: bool) -> str:
        seen.append((repo_id, cache_dir, offline))
        raise config.ModelResolutionError("not cached in this test")

    monkeypatch.setattr(config, "_local_only_downloader", fake_local_only)
    resolution = config.resolve_partial_model(
        env={config.ENV_PARTIAL_MODEL_REPOS: "fast/model"},
        cache_dir=tmp_path / "cache",
    )
    assert resolution is None
    assert len(seen) == 1
    assert seen[0][0] == "fast/model"
    assert seen[0][1] == tmp_path / "cache"


def test_local_only_downloader_forces_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real local-only downloader passes offline=True to the snapshot
    # fetcher no matter what the caller computed: that is the never-download
    # guarantee for live partials.
    downloads: list[tuple[str, Path, bool]] = []

    def fake_snapshot(repo_id: str, cache_dir: Path, offline: bool) -> str:
        downloads.append((repo_id, cache_dir, offline))
        return str(cache_dir)

    monkeypatch.setattr(config, "_download_snapshot", fake_snapshot)
    config._local_only_downloader("fast/model", tmp_path / "cache", False)
    assert downloads == [("fast/model", tmp_path / "cache", True)]
