"""Configuration for ne-asr: ports, cache paths, hotkey binding, model resolver.

The model resolver is deliberately explicit: it never silently picks a random
model. It tries, in order:

1. ``NE_ASR_MODEL_PATH`` -- a local CTranslate2 Whisper directory.
2. The configured Hugging Face repo list (``NE_ASR_MODEL_REPOS`` overrides the
   default list). The preferred repo is ``DontHash/neptrans-v4-ct2``. Each
   failure is logged and surfaced; the chosen resolution records the failures.
3. If nothing works, ``ModelResolutionError`` explains exactly what failed and
   how to fix it.

After a repo has been downloaded once, the default downloader serves it from
the cache without touching the network (unless the files are missing).
"""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

APP_NAME = "ne-asr"
HOST = "127.0.0.1"
DEFAULT_PORT = 8765

ENV_MODEL_PATH = "NE_ASR_MODEL_PATH"
ENV_MODEL_REPOS = "NE_ASR_MODEL_REPOS"
ENV_PORT = "NE_ASR_PORT"
ENV_CACHE_DIR = "NE_ASR_CACHE_DIR"
ENV_OFFLINE = "NE_ASR_OFFLINE"
ENV_HOTKEY = "NE_ASR_HOTKEY"

# Live (realtime) partial transcripts shown while the user is still speaking.
ENV_PARTIALS = "NE_ASR_PARTIALS"
ENV_PARTIAL_INTERVAL = "NE_ASR_PARTIAL_INTERVAL"
ENV_PARTIAL_MAX_S = "NE_ASR_PARTIAL_MAX_S"
ENV_PARTIAL_MODEL_PATH = "NE_ASR_PARTIAL_MODEL_PATH"
ENV_PARTIAL_MODEL_REPOS = "NE_ASR_PARTIAL_MODEL_REPOS"

# Desktop HUD / dictation panel preferences.
ENV_HUD = "NE_ASR_HUD"
ENV_INSERT = "NE_ASR_INSERT"

#: Preferred model first, then medium/small Nepali CT2 fallbacks that ship a
#: complete ``tokenizer.json`` (required for offline faster-whisper loading).
PREFERRED_MODEL_REPO = "DontHash/neptrans-v4-ct2"
FALLBACK_MODEL_REPOS: tuple[str, ...] = (
    "sparshrestha/finetuned-whisper-small-nepali-ct2",
    "ayushkhadkaa/whisper-medium-nepali-ct2-int8",
)
DEFAULT_MODEL_REPOS: tuple[str, ...] = (PREFERRED_MODEL_REPO, *FALLBACK_MODEL_REPOS)

REQUIRED_MODEL_FILES = ("model.bin", "tokenizer.json")

LOGGER = logging.getLogger("ne_asr.config")


class ConfigError(ValueError):
    """Invalid or missing configuration value."""


class ModelResolutionError(RuntimeError):
    """No usable local or downloadable CTranslate2 ASR model was found."""


@dataclass(frozen=True)
class ModelResolution:
    """Where the model came from and which earlier repos failed."""

    path: Path
    source: str  # "env" or "huggingface"
    repo_id: str | None = None
    failures: tuple[str, ...] = ()


Downloader = Callable[[str, Path, bool], str]


# ---------------------------------------------------------------------------
# Paths and ports
# ---------------------------------------------------------------------------


def cache_root(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> Path:
    """Return the cache root: ~/.cache/ne-asr (Linux) or %LOCALAPPDATA%\\ne-asr."""
    env = os.environ if env is None else env
    override = (env.get(ENV_CACHE_DIR) or "").strip()
    if override:
        return Path(override).expanduser()
    plat = sys.platform if platform is None else platform
    if plat.startswith("win"):
        local = (env.get("LOCALAPPDATA") or "").strip()
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        return base / APP_NAME
    xdg = (env.get("XDG_CACHE_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return base / APP_NAME


def model_cache_dir(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> Path:
    """Directory under which Hugging Face model snapshots are cached."""
    return cache_root(env, platform) / "models"


def server_port(env: Mapping[str, str] | None = None) -> int:
    """Port for the local daemon TCP server (bound to 127.0.0.1 only)."""
    env = os.environ if env is None else env
    raw = (env.get(ENV_PORT) or "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError as exc:
        raise ConfigError(
            f"{ENV_PORT} must be an integer between 1 and 65535, got {raw!r}."
        ) from exc
    if not 1 <= port <= 65535:
        raise ConfigError(
            f"{ENV_PORT} must be between 1 and 65535, got {port}."
        )
    return port


# ---------------------------------------------------------------------------
# Hotkey and terminal config
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HotkeyBinding:
    """Names used by each backend for one logical key."""

    name: str
    pynput_key: str
    evdev_name: str
    evdev_code: int


HOTKEY_BINDINGS: dict[str, HotkeyBinding] = {
    # Right Alt = AltGr. KEY_RIGHTALT is Linux input event code 100.
    "right_alt": HotkeyBinding(
        name="right_alt", pynput_key="alt_r", evdev_name="KEY_RIGHTALT", evdev_code=100
    ),
}
DEFAULT_HOTKEY = "right_alt"


def hotkey_binding(env: Mapping[str, str] | None = None) -> HotkeyBinding:
    """Resolve the configured push-to-talk key (default: Right Alt)."""
    env = os.environ if env is None else env
    raw = (env.get(ENV_HOTKEY) or DEFAULT_HOTKEY).strip().lower()
    binding = HOTKEY_BINDINGS.get(raw)
    if binding is None:
        supported = ", ".join(sorted(HOTKEY_BINDINGS))
        raise ConfigError(
            f"Unsupported {ENV_HOTKEY}={raw!r}. Supported values: {supported}. "
            f"Default is {DEFAULT_HOTKEY!r}."
        )
    return binding


# Window classes treated as terminals by the X11 injector (best effort).
TERMINAL_WINDOW_CLASSES: tuple[str, ...] = (
    "gnome-terminal",
    "gnome-terminal-server",
    "konsole",
    "alacritty",
    "kitty",
    "xterm",
    "uxterm",
    "tilix",
    "terminator",
    "wezterm",
)


# ---------------------------------------------------------------------------
# Model resolver
# ---------------------------------------------------------------------------


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def configured_model_repos(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Return the ordered HF repo list, honoring ``NE_ASR_MODEL_REPOS``."""
    env = os.environ if env is None else env
    raw = env.get(ENV_MODEL_REPOS)
    if raw:
        repos = tuple(part.strip() for part in raw.split(",") if part.strip())
        if repos:
            return repos
    return DEFAULT_MODEL_REPOS


def _validate_model_dir(path: Path, *, context: str) -> None:
    if not path.exists():
        raise ModelResolutionError(f"{context}: directory does not exist: {path}")
    if not path.is_dir():
        raise ModelResolutionError(f"{context}: not a directory: {path}")
    missing = [name for name in REQUIRED_MODEL_FILES if not (path / name).is_file()]
    if missing:
        raise ModelResolutionError(
            f"{context}: {path} is not a complete CTranslate2 Whisper model directory "
            f"(missing {', '.join(missing)}). faster-whisper needs model.bin and "
            "tokenizer.json to run offline; a missing tokenizer.json would make it "
            "download openai/whisper-tiny at runtime."
        )


def _download_snapshot(repo_id: str, cache_dir: Path, offline: bool) -> str:
    """Default downloader: serve from cache first, download only if needed."""
    try:
        from huggingface_hub import snapshot_download
        from huggingface_hub.errors import LocalEntryNotFoundError
    except ImportError as exc:  # pragma: no cover - exercised only without deps
        raise ModelResolutionError(
            "huggingface_hub is required to download ASR models. "
            "Fix: python -m pip install huggingface-hub"
        ) from exc

    cache_dir.mkdir(parents=True, exist_ok=True)
    cache = str(cache_dir)
    if offline:
        return snapshot_download(
            repo_id=repo_id, cache_dir=cache, local_files_only=True
        )
    # Local-first: once downloaded, runtime stays offline.
    try:
        return snapshot_download(
            repo_id=repo_id, cache_dir=cache, local_files_only=True
        )
    except LocalEntryNotFoundError:
        pass
    return snapshot_download(
        repo_id=repo_id, cache_dir=cache, local_files_only=False
    )


def resolve_model(
    *,
    cache_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    repos: Sequence[str] | None = None,
    downloader: Downloader | None = None,
    logger: logging.Logger | None = None,
) -> ModelResolution:
    """Resolve the ASR model directory according to the documented order.

    Raises ``ModelResolutionError`` with an actionable message if nothing works.
    """
    env = os.environ if env is None else env
    log = logger or LOGGER

    env_path = (env.get(ENV_MODEL_PATH) or "").strip()
    if env_path:
        path = Path(env_path).expanduser()
        _validate_model_dir(path, context=f"{ENV_MODEL_PATH}={env_path!r}")
        log.info("Using local ASR model from %s: %s", ENV_MODEL_PATH, path)
        return ModelResolution(path=path.resolve(), source="env")

    cache = (
        Path(cache_dir).expanduser()
        if cache_dir is not None
        else model_cache_dir(env)
    )
    repo_list = tuple(repos) if repos is not None else configured_model_repos(env)
    if not repo_list:
        raise ModelResolutionError(
            "No ASR model is configured. Set NE_ASR_MODEL_PATH to a local "
            "CTranslate2 model directory, or set NE_ASR_MODEL_REPOS to one or "
            "more comma-separated Hugging Face repo IDs."
        )

    offline = _is_truthy(env.get(ENV_OFFLINE)) or env.get("HF_HUB_OFFLINE") == "1"
    download = downloader or _download_snapshot
    failures: list[str] = []

    for repo_id in repo_list:
        try:
            local_dir = download(repo_id, cache, offline)
            path = Path(local_dir)
            _validate_model_dir(path, context=f"repo {repo_id!r}")
        except Exception as exc:  # noqa: BLE001 - surfaced below and logged
            detail = f"{type(exc).__name__}: {exc}"
            failures.append(f"{repo_id}: {detail}")
            log.error("ASR model repo %s failed: %s", repo_id, detail)
            continue
        if failures:
            log.warning(
                "Switched to fallback ASR model %s after failures: %s",
                repo_id,
                "; ".join(failures),
            )
        else:
            log.info("Resolved ASR model %s from Hugging Face cache/download: %s", repo_id, path)
        return ModelResolution(
            path=path.resolve(),
            source="huggingface",
            repo_id=repo_id,
            failures=tuple(failures),
        )

    details = "\n".join(f"  - {failure}" for failure in failures)
    raise ModelResolutionError(
        "No ASR model could be resolved.\n"
        f"Tried these Hugging Face repos, in order:\n{details}\n"
        "Fixes:\n"
        "  - Check network/DNS for the first download and retry.\n"
        "  - Point NE_ASR_MODEL_PATH at a local CTranslate2 model directory "
        "(containing model.bin and tokenizer.json).\n"
        "  - Or set NE_ASR_MODEL_REPOS to a comma-separated list of Hugging Face repos."
    )


# ---------------------------------------------------------------------------
# Live partial transcripts (realtime text while speaking)
# ---------------------------------------------------------------------------

#: Seconds between two live transcription passes while recording.
DEFAULT_PARTIAL_INTERVAL_S = 0.75
#: Never run a live pass over more audio than this (bounds how long the final
#: transcription has to wait for an in-flight pass).
DEFAULT_PARTIAL_MAX_S = 15.0
#: Fast model used for the live preview. It is only used when it is already
#: present in the local cache -- partials never trigger a network download.
PREFERRED_PARTIAL_MODEL_REPOS: tuple[str, ...] = (
    "sparshrestha/finetuned-whisper-small-nepali-ct2",
)


def partials_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Live partial transcripts (default on). ``NE_ASR_PARTIALS=0`` disables."""
    env_map = os.environ if env is None else env
    raw = env_map.get(ENV_PARTIALS)
    return True if raw is None else _is_truthy(raw)


def hud_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Floating listening HUD (default on). ``NE_ASR_HUD=0`` disables."""
    env_map = os.environ if env is None else env
    raw = env_map.get(ENV_HUD)
    return True if raw is None else _is_truthy(raw)


def insert_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Insert dictation into the focused app (default on). ``NE_ASR_INSERT=0``
    makes Stop show the transcript in the panel only."""
    env_map = os.environ if env is None else env
    raw = env_map.get(ENV_INSERT)
    return True if raw is None else _is_truthy(raw)


def _float_setting(
    raw: str | None, *, default: float, low: float, high: float, name: str
) -> float:
    text = (raw or "").strip()
    if not text:
        return default
    try:
        value = float(text)
    except ValueError:
        LOGGER.warning("Ignoring invalid %s=%r; using %s", name, text, default)
        return default
    if not low <= value <= high:
        LOGGER.warning("%s=%s outside [%s, %s]; clamping", name, value, low, high)
        return min(high, max(low, value))
    return value


def partial_interval_seconds(env: Mapping[str, str] | None = None) -> float:
    """Seconds between live transcription passes (default 1.5, range 0.2-30)."""
    env_map = os.environ if env is None else env
    return _float_setting(
        env_map.get(ENV_PARTIAL_INTERVAL),
        default=DEFAULT_PARTIAL_INTERVAL_S,
        low=0.2,
        high=30.0,
        name=ENV_PARTIAL_INTERVAL,
    )


def partial_max_seconds(env: Mapping[str, str] | None = None) -> float:
    """Upper bound of audio transcribed by one live pass (default 15 s)."""
    env_map = os.environ if env is None else env
    return _float_setting(
        env_map.get(ENV_PARTIAL_MAX_S),
        default=DEFAULT_PARTIAL_MAX_S,
        low=1.0,
        high=120.0,
        name=ENV_PARTIAL_MAX_S,
    )


def configured_partial_model_repos(
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Ordered repo list for the live-preview model (cached models only)."""
    env_map = os.environ if env is None else env
    raw = env_map.get(ENV_PARTIAL_MODEL_REPOS)
    if raw:
        repos = tuple(part.strip() for part in raw.split(",") if part.strip())
        if repos:
            return repos
    return PREFERRED_PARTIAL_MODEL_REPOS


def _local_only_downloader(repo_id: str, cache_dir: Path, _offline: bool) -> str:
    """Serve a partial model from the cache; never touch the network."""
    return _download_snapshot(repo_id, cache_dir, True)


def resolve_partial_model(
    *,
    cache_dir: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    downloader: Downloader | None = None,
) -> ModelResolution | None:
    """Resolve a fast local model for live partial transcripts, or ``None``.

    Returns ``None`` (instead of raising) whenever no *already cached* model
    is available, so callers can fall back to the primary transcription model.
    ``NE_ASR_MODEL_PATH``/``NE_ASR_MODEL_REPOS`` are intentionally ignored:
    those describe the final-accuracy model, not the live preview one.
    """
    env_map = dict(os.environ if env is None else env)
    log = LOGGER

    env_map.pop(ENV_MODEL_PATH, None)
    env_map.pop(ENV_MODEL_REPOS, None)
    explicit = (env_map.get(ENV_PARTIAL_MODEL_PATH) or "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        try:
            _validate_model_dir(path, context=f"{ENV_PARTIAL_MODEL_PATH}={explicit!r}")
        except ModelResolutionError as exc:
            log.warning("Live-partial model unusable: %s", exc)
            return None
        return ModelResolution(path=path.resolve(), source="env")

    repos = configured_partial_model_repos(env_map)
    if not repos:
        return None
    try:
        resolution = resolve_model(
            repos=repos,
            env=env_map,
            cache_dir=cache_dir,
            downloader=downloader or _local_only_downloader,
            logger=log,
        )
    except ModelResolutionError as exc:
        log.info("No cached live-partial model; using the primary model: %s", exc)
        return None
    log.info(
        "Live partial transcripts use model %s", resolution.repo_id or resolution.path
    )
    return resolution
