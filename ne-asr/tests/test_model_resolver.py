"""Tests for the model resolver and cache layout in ne_asr.config."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from ne_asr import config
from ne_asr.config import (
    ENV_MODEL_PATH,
    ENV_MODEL_REPOS,
    ENV_OFFLINE,
    ModelResolutionError,
    configured_model_repos,
    resolve_model,
)


def make_model_dir(root: Path, name: str = "model") -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "model.bin").write_bytes(b"fake ct2 weights")
    (directory / "tokenizer.json").write_text("{}", encoding="utf-8")
    return directory


def test_env_path_takes_priority(tmp_path: Path) -> None:
    local_model = make_model_dir(tmp_path, "local-model")

    def downloader(*_args, **_kwargs):
        raise AssertionError("downloader must not be called when env path is valid")

    resolution = resolve_model(
        env={ENV_MODEL_PATH: str(local_model)},
        repos=("someone/other",),
        downloader=downloader,
    )
    assert resolution.source == "env"
    assert resolution.path == local_model.resolve()
    assert resolution.repo_id is None
    assert resolution.failures == ()


def test_env_path_missing_fails_loudly(tmp_path: Path) -> None:
    missing = tmp_path / "nope"

    def downloader(*_args, **_kwargs):
        raise AssertionError("downloader must not be called when env path is invalid")

    with pytest.raises(ModelResolutionError) as excinfo:
        resolve_model(env={ENV_MODEL_PATH: str(missing)}, downloader=downloader)
    message = str(excinfo.value)
    assert "NE_ASR_MODEL_PATH" in message
    assert "does not exist" in message


def test_env_path_incomplete_model_explains_missing_tokenizer(tmp_path: Path) -> None:
    incomplete = tmp_path / "incomplete"
    incomplete.mkdir()
    (incomplete / "model.bin").write_bytes(b"weights only")

    with pytest.raises(ModelResolutionError) as excinfo:
        resolve_model(env={ENV_MODEL_PATH: str(incomplete)})
    message = str(excinfo.value)
    assert "tokenizer.json" in message
    assert "model.bin" not in message.split("missing ")[1].split(")")[0]


def test_preferred_repo_is_tried_first(tmp_path: Path) -> None:
    model_dir = make_model_dir(tmp_path, "downloaded")
    calls: list[tuple[str, Path, bool]] = []

    def downloader(repo_id: str, cache_dir: Path, offline: bool) -> str:
        calls.append((repo_id, cache_dir, offline))
        return str(model_dir)

    resolution = resolve_model(
        cache_dir=tmp_path / "cache", env={}, downloader=downloader
    )
    assert [call[0] for call in calls] == [config.PREFERRED_MODEL_REPO]
    assert calls[0][1] == tmp_path / "cache"
    assert calls[0][2] is False
    assert resolution.source == "huggingface"
    assert resolution.repo_id == config.PREFERRED_MODEL_REPO
    assert resolution.path == model_dir.resolve()


def test_fallback_after_failure_is_logged_and_surfaced(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fallback_repo = config.FALLBACK_MODEL_REPOS[0]
    fallback_dir = make_model_dir(tmp_path, "fallback")
    calls: list[str] = []

    def downloader(repo_id: str, cache_dir: Path, offline: bool) -> str:
        calls.append(repo_id)
        if repo_id == config.PREFERRED_MODEL_REPO:
            raise RuntimeError("Repository not found (404)")
        return str(fallback_dir)

    with caplog.at_level(logging.WARNING, logger="ne_asr.config"):
        resolution = resolve_model(
            cache_dir=tmp_path / "cache",
            env={},
            repos=(config.PREFERRED_MODEL_REPO, fallback_repo),
            downloader=downloader,
        )

    assert calls == [config.PREFERRED_MODEL_REPO, fallback_repo]
    assert resolution.repo_id == fallback_repo
    assert resolution.path == fallback_dir.resolve()
    assert len(resolution.failures) == 1
    assert config.PREFERRED_MODEL_REPO in resolution.failures[0]
    assert "Repository not found" in resolution.failures[0]
    # The failure is logged and the switch is surfaced, never silent.
    assert any("failed" in rec.message for rec in caplog.records)
    assert any("fallback" in rec.message.lower() for rec in caplog.records)


def test_download_missing_model_bin_counts_as_failure(tmp_path: Path) -> None:
    empty = tmp_path / "empty-snapshot"
    empty.mkdir()
    good = make_model_dir(tmp_path, "good")

    def downloader(repo_id: str, cache_dir: Path, offline: bool) -> str:
        return str(empty) if repo_id == "bad/repo" else str(good)

    resolution = resolve_model(
        cache_dir=tmp_path / "cache",
        env={},
        repos=("bad/repo", "good/repo"),
        downloader=downloader,
    )
    assert resolution.repo_id == "good/repo"
    assert "missing model.bin" in resolution.failures[0]


def test_all_repos_fail_raises_actionable_error(tmp_path: Path) -> None:
    calls: list[str] = []

    def downloader(repo_id: str, cache_dir: Path, offline: bool) -> str:
        calls.append(repo_id)
        raise OSError(f"cannot reach {repo_id}")

    repos = ("first/repo", "second/repo")
    with pytest.raises(ModelResolutionError) as excinfo:
        resolve_model(cache_dir=tmp_path, env={}, repos=repos, downloader=downloader)
    message = str(excinfo.value)
    assert calls == list(repos)
    assert "first/repo" in message and "second/repo" in message
    assert "NE_ASR_MODEL_PATH" in message
    assert "NE_ASR_MODEL_REPOS" in message
    assert "cannot reach first/repo" in message


def test_no_repos_configured_raises(tmp_path: Path) -> None:
    with pytest.raises(ModelResolutionError):
        resolve_model(cache_dir=tmp_path, env={}, repos=())


def test_env_repo_list_overrides_defaults() -> None:
    env = {ENV_MODEL_REPOS: " custom/one , custom/two,, "}
    assert configured_model_repos(env) == ("custom/one", "custom/two")
    assert configured_model_repos({}) == config.DEFAULT_MODEL_REPOS
    assert configured_model_repos({ENV_MODEL_REPOS: "  ,  "}) == config.DEFAULT_MODEL_REPOS


def test_default_repos_start_with_preferred_and_have_fallbacks() -> None:
    assert config.DEFAULT_MODEL_REPOS[0] == "DontHash/neptrans-v4-ct2"
    assert len(config.DEFAULT_MODEL_REPOS) >= 2
    assert len(set(config.DEFAULT_MODEL_REPOS)) == len(config.DEFAULT_MODEL_REPOS)


def test_offline_flag_is_forwarded_to_downloader(tmp_path: Path) -> None:
    model_dir = make_model_dir(tmp_path, "cached")
    seen: list[bool] = []

    def downloader(repo_id: str, cache_dir: Path, offline: bool) -> str:
        seen.append(offline)
        return str(model_dir)

    resolve_model(
        cache_dir=tmp_path / "cache",
        env={ENV_OFFLINE: "1"},
        repos=("only/repo",),
        downloader=downloader,
    )
    assert seen == [True]


def test_default_downloader_is_local_first_then_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub
    from huggingface_hub.errors import LocalEntryNotFoundError

    calls: list[dict] = []
    cached = make_model_dir(tmp_path, "cached")

    def fake_snapshot_download(**kwargs):
        calls.append(kwargs)
        if kwargs.get("local_files_only"):
            raise LocalEntryNotFoundError("not cached yet")
        return str(cached)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)

    result = config._download_snapshot("owner/repo", tmp_path / "cache", offline=False)
    assert result == str(cached)
    assert [call["local_files_only"] for call in calls] == [True, False]
    assert calls[0]["repo_id"] == "owner/repo"
    assert calls[0]["cache_dir"] == str(tmp_path / "cache")


def test_default_downloader_uses_cache_without_network_when_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub

    calls: list[dict] = []
    cached = make_model_dir(tmp_path, "cached")

    def fake_snapshot_download(**kwargs):
        calls.append(kwargs)
        return str(cached)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)
    result = config._download_snapshot("owner/repo", tmp_path / "cache", offline=False)
    assert result == str(cached)
    # Only the local lookup happened; no network download attempt.
    assert [call["local_files_only"] for call in calls] == [True]


def test_offline_downloader_never_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub
    from huggingface_hub.errors import LocalEntryNotFoundError

    calls: list[dict] = []

    def fake_snapshot_download(**kwargs):
        calls.append(kwargs)
        raise LocalEntryNotFoundError("not cached")

    monkeypatch.setattr(huggingface_hub, "snapshot_download", fake_snapshot_download)
    with pytest.raises(LocalEntryNotFoundError):
        config._download_snapshot("owner/repo", tmp_path / "cache", offline=True)
    assert [call["local_files_only"] for call in calls] == [True]
