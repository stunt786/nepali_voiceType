"""faster-whisper (CTranslate2) wrapper for Nepali/English code-switched ASR.

The model is loaded lazily on first transcription (CPU, int8). Automatic
language detection is used per utterance because mixed Nepali/English speech
may be led by either language. No cloud calls are made: the model is resolved
once through :mod:`ne_asr.config` and then loaded from a local directory.

CLI::

    python -m ne_asr.asr --file tests/fixtures/sample_nepali_mixed.wav
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any, Callable, Mapping

import numpy as np

from ne_asr.config import (
    ENV_MODEL_PATH,
    ModelResolution,
    ModelResolutionError,
    resolve_model,
)

LOGGER = logging.getLogger("ne_asr.asr")

SAMPLE_RATE = 16000
DEVANAGARI_START = 0x0900
DEVANAGARI_END = 0x097F
DEFAULT_LANGUAGE_LABEL = "ne"
#: Use all logical CPUs up to a sensible cap. On the 16-thread i7-13620H used
#: for development, 16 threads cut NepTrans v4 inference from ~13.3s to ~11s.
DEFAULT_CPU_THREADS = max(1, min(16, os.cpu_count() or 4))


class ASRError(RuntimeError):
    """ASR model loading or inference failed."""


def classify_language(text: str, detected_language: str | None = None) -> str:
    """Map a transcript to the protocol language labels ne | en | mixed.

    Script detection decides the label: Devanagari + Latin in the same
    transcript is ``mixed``; Devanagari only is ``ne``; Latin only is ``en``.
    Text with no letters falls back to the detector's language, then ``ne``.
    """
    has_devanagari = any(
        DEVANAGARI_START <= ord(ch) <= DEVANAGARI_END for ch in text
    )
    has_latin = any(("a" <= ch <= "z") or ("A" <= ch <= "Z") for ch in text)
    if has_devanagari and has_latin:
        return "mixed"
    if has_devanagari:
        return "ne"
    if has_latin:
        return "en"
    if detected_language in ("ne", "en"):
        return detected_language
    return DEFAULT_LANGUAGE_LABEL


def _cpu_threads_from_env(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    raw = (env.get("NE_ASR_CPU_THREADS") or "").strip()
    if not raw:
        return DEFAULT_CPU_THREADS
    try:
        value = int(raw)
    except ValueError:
        LOGGER.warning(
            "Ignoring invalid NE_ASR_CPU_THREADS=%r; using %d", raw, DEFAULT_CPU_THREADS
        )
        return DEFAULT_CPU_THREADS
    if value <= 0:
        LOGGER.warning(
            "Ignoring non-positive NE_ASR_CPU_THREADS=%r; using %d",
            raw,
            DEFAULT_CPU_THREADS,
        )
        return DEFAULT_CPU_THREADS
    return value


class Transcriber:
    """Lazy-loading faster-whisper engine configured per the project spec."""

    def __init__(
        self,
        *,
        resolver: Callable[..., ModelResolution] = resolve_model,
        model_resolution: ModelResolution | None = None,
        device: str = "cpu",
        compute_type: str = "int8",
        cpu_threads: int | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._resolver = resolver
        self._model_resolution = model_resolution
        self._device = device
        self._compute_type = compute_type
        self._cpu_threads = (
            _cpu_threads_from_env(env) if cpu_threads is None else int(cpu_threads)
        )
        self._model: Any = None
        self._load_lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def resolution(self) -> ModelResolution | None:
        return self._model_resolution

    @property
    def model_label(self) -> str:
        if self._model_resolution is None:
            return "<unresolved>"
        return self._model_resolution.repo_id or str(self._model_resolution.path)

    @property
    def model_source(self) -> str:
        if self._model_resolution is None:
            return "<unresolved>"
        return self._model_resolution.source

    def _resolve(self) -> ModelResolution:
        if self._model_resolution is None:
            self._model_resolution = self._resolver()
        return self._model_resolution

    def load(self) -> None:
        """Resolve the model if needed and load it into memory (idempotent)."""
        if self._model is not None:
            return
        with self._load_lock:
            if self._model is not None:
                return
            resolution = self._resolve()
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise ASRError(
                    "faster-whisper is not installed. "
                    "Fix: python -m pip install faster-whisper"
                ) from exc
            started = time.perf_counter()
            try:
                self._model = WhisperModel(
                    str(resolution.path),
                    device=self._device,
                    compute_type=self._compute_type,
                    cpu_threads=self._cpu_threads,
                    num_workers=1,
                    local_files_only=True,
                )
            except Exception as exc:  # noqa: BLE001 - wrapped for the user
                self._model = None
                raise ASRError(
                    f"Failed to load ASR model from {resolution.path} "
                    f"(source={resolution.source}, repo={resolution.repo_id}): {exc}"
                ) from exc
            LOGGER.info(
                "Loaded ASR model %s from %s in %.2fs (device=%s, compute_type=%s, cpu_threads=%d)",
                self.model_label,
                resolution.path,
                time.perf_counter() - started,
                self._device,
                self._compute_type,
                self._cpu_threads,
            )

    def transcribe(self, audio: np.ndarray) -> tuple[str, dict[str, Any]]:
        """Transcribe 16 kHz mono float32 audio.

        Returns ``(text, info)`` where ``text`` is stripped and ``info`` holds
        the Whisper-detected language plus the protocol ``language_label``
        (ne | en | mixed). Empty audio returns ``("", info)`` without loading
        the model.
        """
        samples = np.asarray(audio, dtype=np.float32).reshape(-1)
        if samples.size == 0:
            return "", {
                "language": None,
                "language_probability": None,
                "language_label": DEFAULT_LANGUAGE_LABEL,
                "duration_s": 0.0,
                "duration_ms": 0,
                "inference_s": 0.0,
                "segments": 0,
                "model": self.model_label,
                "model_source": self.model_source,
            }
        if not np.all(np.isfinite(samples)):
            samples = np.nan_to_num(samples, copy=False)

        self.load()
        assert self._model is not None
        started = time.perf_counter()
        try:
            segments, info = self._model.transcribe(
                samples,
                language=None,
                task="transcribe",
                beam_size=1,
                condition_on_previous_text=False,
                vad_filter=False,
            )
            parts: list[str] = []
            segment_count = 0
            for segment in segments:  # inference happens while iterating
                parts.append(segment.text)
                segment_count += 1
        except Exception as exc:  # noqa: BLE001
            raise ASRError(f"ASR inference failed: {exc}") from exc
        elapsed = time.perf_counter() - started

        text = "".join(parts).strip()
        detected = getattr(info, "language", None)
        probability = getattr(info, "language_probability", None)
        duration = getattr(info, "duration", None)
        if duration is None:
            duration = samples.size / SAMPLE_RATE
        label = classify_language(text, detected) if text else DEFAULT_LANGUAGE_LABEL
        result_info: dict[str, Any] = {
            "language": detected,
            "language_probability": (
                round(float(probability), 4) if probability is not None else None
            ),
            "language_label": label,
            "duration_s": round(float(duration), 3),
            "duration_ms": int(round(float(duration) * 1000)),
            "inference_s": round(elapsed, 3),
            "segments": segment_count,
            "model": self.model_label,
            "model_source": self.model_source,
        }
        return text, result_info


def transcribe(
    audio: np.ndarray, *, engine: Transcriber | None = None
) -> tuple[str, dict[str, Any]]:
    """Module-level convenience wrapper returning ``(text, info)``."""
    return (engine or Transcriber()).transcribe(audio)


# ---------------------------------------------------------------------------
# WAV helpers and CLI
# ---------------------------------------------------------------------------


def resample_linear(
    samples: np.ndarray, src_rate: int, dst_rate: int
) -> np.ndarray:
    """Simple linear-interpolation resampler for test/CLI WAV input."""
    if src_rate == dst_rate or samples.size == 0:
        return np.asarray(samples, dtype=np.float32)
    n_out = max(1, int(round(samples.size * dst_rate / src_rate)))
    old_x = np.arange(samples.size, dtype=np.float64) / float(src_rate)
    new_x = np.arange(n_out, dtype=np.float64) / float(dst_rate)
    return np.interp(new_x, old_x, samples.astype(np.float64)).astype(np.float32)


def load_wav_16k_mono(path: str | Path) -> np.ndarray:
    """Load an uncompressed PCM WAV as 16 kHz mono float32."""
    wav_path = Path(path)
    if not wav_path.is_file():
        raise FileNotFoundError(f"WAV file not found: {wav_path}")
    try:
        with wave.open(str(wav_path), "rb") as handle:
            channels = handle.getnchannels()
            sample_width = handle.getsampwidth()
            rate = handle.getframerate()
            frames = handle.readframes(handle.getnframes())
    except (wave.Error, EOFError) as exc:
        raise ASRError(
            f"Cannot read {wav_path} as an uncompressed PCM WAV ({exc}). "
            "Convert it first: ffmpeg -i input -ar 16000 -ac 1 -sample_fmt s16 out.wav"
        ) from exc
    if channels <= 0 or rate <= 0:
        raise ASRError(f"Invalid WAV header in {wav_path}")

    if sample_width == 1:
        data = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sample_width == 2:
        data = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    elif sample_width == 3:
        raw = np.frombuffer(frames, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        values = raw[:, 0] | (raw[:, 1] << 8) | (raw[:, 2] << 16)
        values = np.where(values & 0x800000, values - 0x1000000, values)
        data = values.astype(np.float32) / 8388608.0
    elif sample_width == 4:
        data = np.frombuffer(frames, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise ASRError(
            f"Unsupported WAV sample width ({sample_width} bytes) in {wav_path}. "
            "Convert to 16-bit PCM: ffmpeg -i input -ar 16000 -ac 1 -sample_fmt s16 out.wav"
        )

    if channels > 1:
        usable = (data.size // channels) * channels
        data = data[:usable].reshape(-1, channels).mean(axis=1)
    data = np.asarray(data, dtype=np.float32).reshape(-1)
    if rate != SAMPLE_RATE:
        data = resample_linear(data, rate, SAMPLE_RATE)
    return np.ascontiguousarray(data, dtype=np.float32)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ne_asr.asr",
        description=(
            "Transcribe a WAV file offline with the Nepali/English "
            "CTranslate2 Whisper model."
        ),
    )
    parser.add_argument(
        "--file", required=True, help="Path to an uncompressed PCM WAV file."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print the transcript and metadata as one JSON object.",
    )
    parser.add_argument(
        "--model-dir",
        default=None,
        help="Use this local CTranslate2 model directory (overrides resolver).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    args = _build_parser().parse_args(argv)
    try:
        audio = load_wav_16k_mono(args.file)
        resolution: ModelResolution | None = None
        if args.model_dir:
            env = dict(os.environ)
            env[ENV_MODEL_PATH] = args.model_dir
            resolution = resolve_model(env=env)

        load_started = time.perf_counter()
        engine = Transcriber(model_resolution=resolution)
        engine.load()
        load_s = time.perf_counter() - load_started
        text, info = engine.transcribe(audio)
    except (ASRError, ModelResolutionError, FileNotFoundError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if info.get("inference_s") is None:
        info["inference_s"] = 0.0
    load_s = round(load_s, 3)
    if args.as_json:
        payload = {
            "text": text,
            "language": info.get("language_label"),
            "detected_language": info.get("language"),
            "detected_language_probability": info.get("language_probability"),
            "duration_s": round(audio.size / SAMPLE_RATE, 3),
            "inference_s": info.get("inference_s"),
            "model_load_s": load_s,
            "model": engine.model_label,
            "model_source": engine.model_source,
        }
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"File: {args.file}")
        print(f"Audio duration: {audio.size / SAMPLE_RATE:.2f}s")
        print(f"Model: {engine.model_label} (source: {engine.model_source})")
        print(
            "Detected language: "
            f"{info.get('language')} (label: {info.get('language_label')}, "
            f"probability: {info.get('language_probability')})"
        )
        print(f"Transcript: {text}")
        print(
            f"Latency: {info.get('inference_s', 0.0):.2f}s inference "
            f"(model load {load_s:.2f}s)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
