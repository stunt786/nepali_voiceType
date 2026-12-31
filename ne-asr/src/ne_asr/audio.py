"""Microphone capture, ring buffer, and energy-based VAD trimming.

Capture uses ``sounddevice`` (PortAudio): 16 kHz, mono, float32 internally so
the same code runs on PipeWire/PulseAudio now and on Windows later. The
``sounddevice`` import is deferred until capture starts so importing this
module (and running VAD unit tests) does not require the PortAudio library.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np

SAMPLE_RATE = 16000
CHANNELS = 1
DTYPE = "float32"


class AudioCaptureError(RuntimeError):
    """Microphone capture failed, with an actionable explanation."""


class RingBuffer:
    """Fixed-capacity mono float32 ring buffer (oldest samples overwritten)."""

    def __init__(self, capacity: int) -> None:
        if capacity <= 0:
            raise ValueError("RingBuffer capacity must be positive")
        self._capacity = int(capacity)
        self._buffer = np.zeros(self._capacity, dtype=np.float32)
        self._write_index = 0
        self._filled = 0
        self._lock = threading.Lock()

    @property
    def capacity(self) -> int:
        return self._capacity

    def __len__(self) -> int:
        return self._filled

    def clear(self) -> None:
        with self._lock:
            self._buffer.fill(0.0)
            self._write_index = 0
            self._filled = 0

    def write(self, samples: np.ndarray) -> None:
        """Append float samples; overwrite the oldest data when full."""
        block = np.asarray(samples, dtype=np.float32).reshape(-1)
        if block.size == 0:
            return
        with self._lock:
            count = block.size
            if count >= self._capacity:
                self._buffer[:] = block[-self._capacity :]
                self._write_index = 0
                self._filled = self._capacity
                return
            end = self._write_index + count
            if end <= self._capacity:
                self._buffer[self._write_index : end] = block
            else:
                first = self._capacity - self._write_index
                self._buffer[self._write_index :] = block[:first]
                self._buffer[: count - first] = block[first:]
            self._write_index = end % self._capacity
            self._filled = min(self._capacity, self._filled + count)

    def snapshot(self) -> np.ndarray:
        """Return recorded samples in chronological order (a copy)."""
        with self._lock:
            if self._filled == 0:
                return np.zeros(0, dtype=np.float32)
            if self._filled < self._capacity:
                return self._buffer[: self._filled].copy()
            if self._write_index == 0:
                return self._buffer.copy()
            return np.concatenate(
                (self._buffer[self._write_index :], self._buffer[: self._write_index])
            ).astype(np.float32, copy=False)


@dataclass(frozen=True)
class VadConfig:
    """Energy-based voice activity gate settings."""

    sample_rate: int = SAMPLE_RATE
    frame_ms: int = 30
    #: Absolute RMS threshold for a frame to count as speech. Speech is usually
    #: well above 0.01 RMS at normal mic gain; 0.004 is a permissive floor.
    min_speech_rms: float = 0.004
    #: Silence kept before the first and after the last speech frame.
    padding_ms: int = 200
    #: Reject utterances with less actual speech energy than this (3 frames at
    #: the default frame size, which filters out short clicks/pops).
    min_speech_ms: int = 90


def _frame_rms(samples: np.ndarray, frame_length: int) -> np.ndarray:
    n_frames = int(np.ceil(samples.size / frame_length))
    padded_size = n_frames * frame_length
    if padded_size != samples.size:
        padded = np.pad(samples, (0, padded_size - samples.size))
    else:
        padded = samples
    frames = padded.reshape(n_frames, frame_length).astype(np.float64)
    return np.sqrt(np.mean(frames * frames, axis=1))


def trim_silence(
    audio: np.ndarray, config: VadConfig | None = None
) -> np.ndarray:
    """Trim leading/trailing silence using a simple frame-energy gate.

    Returns a float32 array (empty if no speech was detected).
    """
    cfg = config or VadConfig()
    samples = np.asarray(audio, dtype=np.float32).reshape(-1)
    empty = np.zeros(0, dtype=np.float32)
    if samples.size == 0:
        return empty

    frame_length = max(1, int(cfg.sample_rate * cfg.frame_ms / 1000))
    rms = _frame_rms(samples, frame_length)
    active = rms >= cfg.min_speech_rms
    active_frames = int(np.count_nonzero(active))
    if active_frames == 0:
        return empty

    speech_ms = active_frames * cfg.frame_ms
    if speech_ms < cfg.min_speech_ms:
        return empty

    indices = np.flatnonzero(active)
    first_frame = int(indices[0])
    last_frame = int(indices[-1])
    padding_frames = int(round(cfg.padding_ms / cfg.frame_ms))
    start = max(0, (first_frame - padding_frames) * frame_length)
    end = min(samples.size, (last_frame + 1 + padding_frames) * frame_length)
    return np.ascontiguousarray(samples[start:end], dtype=np.float32)


def _load_sounddevice() -> Any:
    try:
        import sounddevice as sd
    except OSError as exc:
        raise AudioCaptureError(
            "PortAudio shared library is not available "
            f"({exc}). Fix: sudo apt install -y libportaudio2, then verify with: "
            "python -c \"import sounddevice; print(sounddevice.query_devices())\""
        ) from exc
    except ImportError as exc:
        raise AudioCaptureError(
            "sounddevice is not installed. Fix: python -m pip install sounddevice"
        ) from exc
    return sd


def _start_error(exc: Exception) -> str:
    return (
        f"Could not start microphone capture: {exc}. "
        "Check that an input device exists with: "
        "python -c \"import sounddevice; print(sounddevice.query_devices())\". "
        "On Linux, PortAudio comes from: sudo apt install -y libportaudio2"
    )


@dataclass(frozen=True)
class MicrophoneProbe:
    """Result of checking whether the microphone can actually be opened."""

    ok: bool
    device_name: str = ""
    device_index: int | None = None
    sample_rate: int = SAMPLE_RATE
    frames: int = 0
    rms: float = 0.0
    peak: float = 0.0
    error: str = ""


def _probe_error(exc: Exception) -> str:
    return (
        f"Could not access the microphone: {exc}. "
        "Check that an input device exists with: "
        "python -c \"import sounddevice; print(sounddevice.query_devices())\". "
        "On Linux, make sure Settings → Privacy & Security → Microphone is on, "
        "the microphone is not muted, and PipeWire/PulseAudio is running "
        "(PortAudio comes from: sudo apt install -y libportaudio2)."
    )


def probe_microphone(
    device: int | str | None = None,
    *,
    sample_rate: int = SAMPLE_RATE,
    duration: float = 0.35,
) -> MicrophoneProbe:
    """Open the input device briefly to verify microphone access.

    This is what the desktop UI's *Enable Microphone Access* button calls:
    it proves the OS/PipeWire and PortAudio path works and captures a short
    sample level. It returns an actionable error instead of raising.
    """
    if sample_rate <= 0 or duration <= 0:
        raise ValueError("sample_rate and duration must be positive")
    try:
        sd = _load_sounddevice()
    except AudioCaptureError as exc:
        return MicrophoneProbe(False, error=str(exc), sample_rate=sample_rate)
    device_name = ""
    device_index: int | None = device if isinstance(device, int) else None
    try:
        if device is None:
            info = sd.query_devices(kind="input")
            with contextlib.suppress(Exception):
                default = sd.default.device
                candidate = int(default[0])
                if candidate >= 0:
                    device_index = candidate
        else:
            info = sd.query_devices(device, "input")
        device_name = str(info.get("name", "default"))
        frames = max(1, int(round(sample_rate * duration)))
        with sd.InputStream(
            samplerate=sample_rate,
            channels=CHANNELS,
            dtype=DTYPE,
            device=device,
            blocksize=0,
        ) as stream:
            data, _overflowed = stream.read(frames)
        samples = np.asarray(data, dtype=np.float32).reshape(-1)
        if samples.size == 0:
            return MicrophoneProbe(
                False,
                device_name=device_name,
                device_index=device_index,
                sample_rate=sample_rate,
                error=(
                    "Microphone opened but returned no audio samples. "
                    "Check the input device in Sound settings and try again."
                ),
            )
        rms = float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))
        peak = float(np.max(np.abs(samples)))
        return MicrophoneProbe(
            True,
            device_name=device_name,
            device_index=device_index,
            sample_rate=sample_rate,
            frames=int(samples.size),
            rms=rms,
            peak=peak,
        )
    except Exception as exc:  # noqa: BLE001 - surfaced as actionable error
        return MicrophoneProbe(
            False,
            device_name=device_name,
            device_index=device_index,
            sample_rate=sample_rate,
            error=_probe_error(exc),
        )


def microphone_disabled_by_os(
    env: Mapping[str, str] | None = None,
) -> bool | None:
    """Check GNOME's microphone privacy switch.

    Returns ``True`` when ``org.gnome.desktop.privacy disable-microphone`` is
    on, ``False`` when it is off, and ``None`` when the setting cannot be read
    (non-GNOME Linux, non-Linux OS, or ``gsettings`` unavailable). This only
    reads the setting; it never changes the user's privacy preference.
    """
    if not sys.platform.startswith("linux"):
        return None
    if shutil.which("gsettings") is None:
        return None
    env_map = os.environ if env is None else env
    try:
        result = subprocess.run(
            [
                "gsettings",
                "get",
                "org.gnome.desktop.privacy",
                "disable-microphone",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            env=dict(env_map),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip().lower()
    if value in {"true", "1"}:
        return True
    if value in {"false", "0"}:
        return False
    return None


class AudioRecorder:
    """Capture 16 kHz mono float32 audio into a ring buffer on demand.

    Call :meth:`start` when push-to-talk goes down and :meth:`stop` when it is
    released. The raw recording is returned; use :func:`trim_silence` (or
    :meth:`stop_and_trim`) to remove leading/trailing silence. Recordings longer
    than ``max_seconds`` keep the most recent ``max_seconds`` of audio.
    """

    def __init__(
        self,
        *,
        sample_rate: int = SAMPLE_RATE,
        max_seconds: float = 120.0,
        device: int | str | None = None,
        vad: VadConfig | None = None,
        blocksize: int = 0,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        if max_seconds <= 0:
            raise ValueError("max_seconds must be positive")
        self.sample_rate = sample_rate
        self.vad = vad or VadConfig(sample_rate=sample_rate)
        self.device = device
        self.blocksize = blocksize
        self._ring = RingBuffer(int(round(sample_rate * max_seconds)))
        self._stream: Any = None
        self._recording = False
        self._lock = threading.Lock()
        self._status_flags: list[str] = []

    @property
    def recording(self) -> bool:
        return self._recording

    @property
    def status_flags(self) -> list[str]:
        """PortAudio status warnings observed during the last recording."""
        return list(self._status_flags)

    def _callback(
        self,
        indata: np.ndarray,
        frames: int,
        time_info: Any,
        status: Any,
    ) -> None:
        if status:
            self._status_flags.append(str(status))
        self._ring.write(indata[:, 0])

    def start(self) -> None:
        """Open the microphone stream and begin appending into the ring buffer."""
        with self._lock:
            if self._recording:
                raise AudioCaptureError("Recording is already in progress.")
            sd = _load_sounddevice()
            self._ring.clear()
            self._status_flags.clear()
            try:
                stream = sd.InputStream(
                    samplerate=self.sample_rate,
                    channels=CHANNELS,
                    dtype=DTYPE,
                    callback=self._callback,
                    device=self.device,
                    blocksize=self.blocksize,
                )
                stream.start()
            except Exception as exc:  # noqa: BLE001 - wrapped with actionable help
                self._stream = None
                raise AudioCaptureError(_start_error(exc)) from exc
            self._stream = stream
            self._recording = True

    def stop(self) -> np.ndarray:
        """Stop capture and return the raw float32 recording (may include silence)."""
        with self._lock:
            if not self._recording or self._stream is None:
                raise AudioCaptureError("No recording is in progress.")
            stream = self._stream
            self._stream = None
            self._recording = False
        try:
            stream.stop()
            stream.close()
        except Exception:  # noqa: BLE001 - device may already be gone
            pass
        return self._ring.snapshot()

    def snapshot(self) -> np.ndarray:
        """Return a copy of the audio captured so far (capture keeps running).

        Used by the daemon to run live partial transcriptions while the user
        is still speaking; :meth:`stop` still returns the full recording.
        """
        return self._ring.snapshot()

    def stop_and_trim(self) -> np.ndarray:
        """Stop capture, then trim leading/trailing silence (empty if none)."""
        return trim_silence(self.stop(), self.vad)

    def abort(self) -> None:
        """Stop capture without returning audio (used on shutdown)."""
        with self._lock:
            stream = self._stream
            self._stream = None
            self._recording = False
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:  # noqa: BLE001
                pass
