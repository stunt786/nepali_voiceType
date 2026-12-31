"""Unit tests for the ring buffer, VAD trimmer, and recorder plumbing."""

from __future__ import annotations

import subprocess
import sys
import types

import numpy as np
import pytest

from ne_asr.audio import (
    SAMPLE_RATE,
    AudioCaptureError,
    AudioRecorder,
    MicrophoneProbe,
    RingBuffer,
    VadConfig,
    microphone_disabled_by_os,
    probe_microphone,
    trim_silence,
)


def test_ring_buffer_keeps_chronological_order() -> None:
    ring = RingBuffer(5)
    ring.write(np.array([1, 2, 3], dtype=np.float32))
    np.testing.assert_array_equal(ring.snapshot(), [1, 2, 3])
    assert len(ring) == 3

    ring.write(np.array([4, 5, 6], dtype=np.float32))
    np.testing.assert_array_equal(ring.snapshot(), [2, 3, 4, 5, 6])
    assert len(ring) == 5


def test_ring_buffer_wraparound_and_oversize_write() -> None:
    ring = RingBuffer(4)
    ring.write(np.array([1, 2, 3], dtype=np.float32))
    ring.write(np.array([4, 5], dtype=np.float32))
    np.testing.assert_array_equal(ring.snapshot(), [2, 3, 4, 5])

    ring.write(np.arange(10, dtype=np.float32))
    np.testing.assert_array_equal(ring.snapshot(), [6, 7, 8, 9])

    ring.clear()
    assert len(ring) == 0
    np.testing.assert_array_equal(ring.snapshot(), np.zeros(0, dtype=np.float32))


def _tone(seconds: float, amplitude: float = 0.2) -> np.ndarray:
    t = np.arange(int(seconds * SAMPLE_RATE), dtype=np.float32) / SAMPLE_RATE
    return (amplitude * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)


def _silence(seconds: float) -> np.ndarray:
    return np.zeros(int(seconds * SAMPLE_RATE), dtype=np.float32)


def test_trim_silence_removes_leading_and_trailing_silence() -> None:
    audio = np.concatenate([_silence(1.0), _tone(1.0), _silence(1.5)])
    trimmed = trim_silence(audio)
    assert trimmed.dtype == np.float32
    # 1s speech + 200ms padding on each side, with frame quantization.
    assert 1.35 * SAMPLE_RATE <= trimmed.size <= 1.45 * SAMPLE_RATE
    # The first and last 50 ms are padding (low energy) and middle is speech.
    head = trimmed[: int(0.05 * SAMPLE_RATE)]
    tail = trimmed[-int(0.05 * SAMPLE_RATE) :]
    assert float(np.sqrt(np.mean(head * head))) < 0.01
    assert float(np.sqrt(np.mean(tail * tail))) < 0.01
    middle = trimmed[int(0.4 * SAMPLE_RATE) : int(0.6 * SAMPLE_RATE)]
    assert float(np.sqrt(np.mean(middle * middle))) > 0.1


def test_trim_silence_no_speech_returns_empty() -> None:
    assert trim_silence(_silence(2.0)).size == 0
    quiet_noise = np.random.default_rng(0).normal(0, 0.0005, SAMPLE_RATE).astype(
        np.float32
    )
    assert trim_silence(quiet_noise).size == 0
    assert trim_silence(np.zeros(0, dtype=np.float32)).size == 0


def test_trim_silence_rejects_tiny_click() -> None:
    click = np.zeros(SAMPLE_RATE, dtype=np.float32)
    click[SAMPLE_RATE // 2 : SAMPLE_RATE // 2 + 240] = 0.5  # 15 ms
    assert trim_silence(click).size == 0


def test_trim_silence_respects_padding_configuration() -> None:
    audio = np.concatenate([_silence(0.5), _tone(0.5), _silence(0.5)])
    no_padding = trim_silence(audio, VadConfig(padding_ms=0))
    padded = trim_silence(audio, VadConfig(padding_ms=200))
    assert no_padding.size < padded.size
    assert 0.45 * SAMPLE_RATE <= no_padding.size <= 0.55 * SAMPLE_RATE


def test_recorder_stop_without_start_raises() -> None:
    recorder = AudioRecorder()
    with pytest.raises(AudioCaptureError, match="No recording"):
        recorder.stop()
    with pytest.raises(AudioCaptureError, match="No recording"):
        recorder.stop_and_trim()


def test_recorder_uses_sounddevice_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict] = []

    class FakeInputStream:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.started = False
            self.stopped = False
            self.closed = False
            created.append(kwargs)

        def start(self):
            self.started = True
            callback = self.kwargs["callback"]
            block = np.full((1600, 1), 0.25, dtype=np.float32)
            callback(block, 1600, None, None)
            callback(block, 1600, None, "input overflow")

        def stop(self):
            self.stopped = True

        def close(self):
            self.closed = True

    fake_module = types.SimpleNamespace(InputStream=FakeInputStream)
    monkeypatch.setitem(sys.modules, "sounddevice", fake_module)

    recorder = AudioRecorder(max_seconds=0.2)
    recorder.start()
    assert recorder.recording
    with pytest.raises(AudioCaptureError, match="already in progress"):
        recorder.start()
    raw = recorder.stop()
    assert not recorder.recording
    np.testing.assert_allclose(raw, np.full(3200, 0.25, dtype=np.float32))
    assert recorder.status_flags == ["input overflow"]
    assert created[0]["samplerate"] == SAMPLE_RATE
    assert created[0]["channels"] == 1
    assert created[0]["dtype"] == "float32"


class _FailingStream:
    def __init__(self, **kwargs):
        raise RuntimeError("no default input device")


def test_recorder_start_failure_has_actionable_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules, "sounddevice", types.SimpleNamespace(InputStream=_FailingStream)
    )
    recorder = AudioRecorder()
    with pytest.raises(AudioCaptureError) as excinfo:
        recorder.start()
    message = str(excinfo.value)
    assert "libportaudio2" in message
    assert "query_devices" in message
    assert not recorder.recording


# ---------------------------------------------------------------------------
# Microphone access probe (UI "Enable Microphone Access")
# ---------------------------------------------------------------------------


class FakeProbeStream:
    def __init__(self, module, **kwargs):
        module.stream_kwargs.append(kwargs)
        if module.stream_error is not None:
            raise module.stream_error
        self.module = module

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self, frames):
        self.module.read_frames.append(frames)
        return self.module.read_data(frames), False


def _fake_sounddevice(
    *,
    device_name: str = "USB Mic",
    default_device=(2, -1),
    read_data=None,
    stream_error: Exception | None = None,
) -> types.SimpleNamespace:
    module = types.SimpleNamespace(
        query_calls=[],
        stream_kwargs=[],
        read_frames=[],
        stream_error=stream_error,
        default=types.SimpleNamespace(device=default_device),
    )
    module.read_data = read_data or (
        lambda frames: np.full((frames, 1), 0.5, dtype=np.float32)
    )

    def query_devices(*args, **kwargs):
        module.query_calls.append((args, kwargs))
        return {"name": device_name}

    def input_stream(**kwargs):
        return FakeProbeStream(module, **kwargs)

    module.query_devices = query_devices
    module.InputStream = input_stream
    return module


def test_probe_microphone_default_device_captures_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ne_asr import audio

    fake = _fake_sounddevice()
    monkeypatch.setattr(audio, "_load_sounddevice", lambda: fake)

    probe = probe_microphone(sample_rate=8000, duration=0.01)

    assert isinstance(probe, MicrophoneProbe)
    assert probe.ok is True
    assert probe.device_name == "USB Mic"
    assert probe.device_index == 2
    assert probe.sample_rate == 8000
    assert probe.frames == 80
    assert probe.rms == pytest.approx(0.5)
    assert probe.peak == pytest.approx(0.5)
    assert probe.error == ""
    assert fake.query_calls == [((), {"kind": "input"})]
    assert fake.read_frames == [80]
    kwargs = fake.stream_kwargs[0]
    assert kwargs["samplerate"] == 8000
    assert kwargs["channels"] == 1
    assert kwargs["dtype"] == "float32"
    assert kwargs["device"] is None
    assert kwargs["blocksize"] == 0


def test_probe_microphone_explicit_device_and_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ne_asr import audio

    fake = _fake_sounddevice(device_name="Explicit Mic")
    monkeypatch.setattr(audio, "_load_sounddevice", lambda: fake)
    probe = probe_microphone(3, sample_rate=16000, duration=0.01)
    assert probe.ok and probe.device_index == 3
    assert fake.query_calls == [((3, "input"), {})]
    assert fake.stream_kwargs[0]["device"] == 3

    fake2 = _fake_sounddevice(device_name="Named Mic")
    monkeypatch.setattr(audio, "_load_sounddevice", lambda: fake2)
    probe2 = probe_microphone("hw:1", sample_rate=16000, duration=0.01)
    assert probe2.ok and probe2.device_index is None
    assert fake2.query_calls == [(("hw:1", "input"), {})]
    assert fake2.stream_kwargs[0]["device"] == "hw:1"


def test_probe_microphone_default_index_ignored_when_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ne_asr import audio

    fake = _fake_sounddevice(default_device=(-1, -1))
    monkeypatch.setattr(audio, "_load_sounddevice", lambda: fake)
    probe = probe_microphone(sample_rate=16000, duration=0.01)
    assert probe.ok is True
    assert probe.device_index is None


def test_probe_microphone_no_samples_is_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ne_asr import audio

    fake = _fake_sounddevice(
        read_data=lambda _frames: np.zeros((0, 1), dtype=np.float32)
    )
    monkeypatch.setattr(audio, "_load_sounddevice", lambda: fake)
    probe = probe_microphone(sample_rate=16000, duration=0.01)
    assert probe.ok is False
    assert probe.frames == 0
    assert probe.device_name == "USB Mic"
    assert "returned no audio samples" in probe.error
    assert "Sound settings" in probe.error


def test_probe_microphone_stream_error_is_actionable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ne_asr import audio

    fake = _fake_sounddevice(stream_error=RuntimeError("PortAudio error: busy"))
    monkeypatch.setattr(audio, "_load_sounddevice", lambda: fake)
    probe = probe_microphone(sample_rate=16000, duration=0.01)
    assert probe.ok is False
    assert probe.device_name == "USB Mic"
    assert "Could not access the microphone" in probe.error
    assert "PortAudio error: busy" in probe.error
    assert "libportaudio2" in probe.error
    assert "Privacy & Security" in probe.error


def test_probe_microphone_missing_library_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ne_asr import audio

    def unavailable():
        raise AudioCaptureError(
            "sounddevice is not installed. Fix: python -m pip install sounddevice"
        )

    monkeypatch.setattr(audio, "_load_sounddevice", unavailable)
    probe = probe_microphone(sample_rate=22050, duration=0.01)
    assert probe.ok is False
    assert probe.sample_rate == 22050
    assert "sounddevice is not installed" in probe.error


def test_probe_microphone_validates_arguments() -> None:
    with pytest.raises(ValueError, match="positive"):
        probe_microphone(sample_rate=0)
    with pytest.raises(ValueError, match="positive"):
        probe_microphone(duration=0)
    with pytest.raises(ValueError, match="positive"):
        probe_microphone(duration=-1.0)


# ---------------------------------------------------------------------------
# GNOME microphone privacy switch (read-only)
# ---------------------------------------------------------------------------


def _install_fake_gsettings(
    monkeypatch: pytest.MonkeyPatch, run_result=None, which_result="/usr/bin/gsettings"
):
    from ne_asr import audio

    recorded: list[dict] = []

    monkeypatch.setattr(audio.sys, "platform", "linux")
    monkeypatch.setattr(
        audio.shutil, "which", lambda name: which_result if name == "gsettings" else None
    )

    def fake_run(command, **kwargs):
        recorded.append({"command": command, **kwargs})
        if isinstance(run_result, Exception):
            raise run_result
        return run_result

    monkeypatch.setattr(audio.subprocess, "run", fake_run)
    return recorded


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        ("true\n", True),
        ("TRUE\n", True),
        ("1\n", True),
        ("false\n", False),
        ("FALSE\n", False),
        ("0\n", False),
        ("maybe\n", None),
        ("", None),
    ],
)
def test_microphone_disabled_by_os_reads_gsettings(
    monkeypatch: pytest.MonkeyPatch, stdout: str, expected: bool | None
) -> None:
    recorded = _install_fake_gsettings(
        monkeypatch, subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
    )
    assert microphone_disabled_by_os({}) is expected
    assert len(recorded) == 1
    call = recorded[0]
    assert call["command"] == [
        "gsettings",
        "get",
        "org.gnome.desktop.privacy",
        "disable-microphone",
    ]
    assert "set" not in call["command"]
    assert call["timeout"] == 2.0
    assert call["capture_output"] is True
    assert call["text"] is True


def test_microphone_disabled_by_os_handles_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_gsettings(
        monkeypatch, subprocess.CompletedProcess([], 1, stdout="true\n", stderr="err")
    )
    assert microphone_disabled_by_os({}) is None

    _install_fake_gsettings(
        monkeypatch,
        subprocess.TimeoutExpired(cmd=["gsettings"], timeout=2.0),
    )
    assert microphone_disabled_by_os({}) is None

    _install_fake_gsettings(monkeypatch, OSError("no bus"))
    assert microphone_disabled_by_os({}) is None


def test_microphone_disabled_by_os_without_gsettings_or_linux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ne_asr import audio

    monkeypatch.setattr(audio.sys, "platform", "linux")
    monkeypatch.setattr(audio.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        audio.subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    assert microphone_disabled_by_os({}) is None

    recorded = _install_fake_gsettings(
        monkeypatch, subprocess.CompletedProcess([], 0, stdout="true\n", stderr="")
    )
    monkeypatch.setattr(audio.sys, "platform", "darwin")
    assert microphone_disabled_by_os({}) is None
    assert recorded == []


def test_microphone_disabled_by_os_passes_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = _install_fake_gsettings(
        monkeypatch, subprocess.CompletedProcess([], 0, stdout="false\n", stderr="")
    )
    env = {"PATH": "/custom/bin", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/bus"}
    assert microphone_disabled_by_os(env) is False
    assert recorded[0]["env"] == env
    assert recorded[0]["env"] is not env
