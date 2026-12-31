"""Headless acceptance tests for the asyncio daemon (TCP + JSON protocol)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import time
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import numpy as np
import pytest

from ne_asr import protocol
from ne_asr.asr import ASRError
from ne_asr.audio import AudioCaptureError
from ne_asr.daemon import ASRDaemon


class FakeRecorder:
    sample_rate = 16000

    def __init__(self, audio: np.ndarray | None = None, start_error: Exception | None = None):
        self.audio = (
            np.ones(1600, dtype=np.float32) if audio is None else audio
        )
        self.start_error = start_error
        self.starts = 0
        self.stops = 0
        self.aborts = 0

    def start(self) -> None:
        if self.start_error is not None:
            raise self.start_error
        self.starts += 1

    def stop_and_trim(self) -> np.ndarray:
        self.stops += 1
        if self.start_error is not None:
            raise self.start_error
        return self.audio

    def abort(self) -> None:
        self.aborts += 1


class FakeTranscriber:
    def __init__(
        self,
        result: tuple[str, dict[str, Any]] = (
            "नमस्ते hello",
            {"language": "ne", "language_label": "mixed"},
        ),
        error: Exception | None = None,
        delay: float = 0.0,
    ):
        self.result = result
        self.error = error
        self.delay = delay
        self.calls: list[np.ndarray] = []

    def transcribe(self, audio: np.ndarray) -> tuple[str, dict[str, Any]]:
        self.calls.append(np.asarray(audio).copy())
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


@asynccontextmanager
async def running_daemon(
    transcriber: FakeTranscriber | None = None,
    recorder: FakeRecorder | None = None,
) -> AsyncIterator[tuple[ASRDaemon, int, FakeTranscriber, FakeRecorder]]:
    fake_transcriber = transcriber or FakeTranscriber()
    fake_recorder = recorder or FakeRecorder()
    daemon = ASRDaemon(
        port=0,
        transcriber=fake_transcriber,
        recorder_factory=lambda: fake_recorder,
    )
    await daemon.start()
    port = daemon.bound_port
    assert port is not None and port > 0
    try:
        yield daemon, port, fake_transcriber, fake_recorder
    finally:
        await daemon.shutdown()


async def exchange(port: int, payload: bytes, responses: int) -> list[dict[str, Any]]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(payload)
        await writer.drain()
        out: list[dict[str, Any]] = []
        for _ in range(responses):
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            assert line, "server closed connection before sending expected response"
            out.append(json.loads(line.decode("utf-8")))
        return out
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


def test_daemon_binds_loopback_only_and_ping_ok() -> None:
    async def scenario() -> None:
        async with running_daemon() as (daemon, port, transcriber, _recorder):
            server = daemon._server
            assert server is not None
            sockname = server.sockets[0].getsockname()
            assert sockname[0] == "127.0.0.1"
            assert daemon.host == "127.0.0.1"
            responses = await exchange(port, b'{"cmd":"ping"}\n', 1)
            assert responses == [{"ok": True}]
            # ping must not trigger model loading / transcription
            assert transcriber.calls == []

    asyncio.run(scenario())


def test_invalid_messages_get_json_errors_and_connection_survives() -> None:
    async def scenario() -> None:
        async with running_daemon() as (_daemon, port, _t, _r):
            payload = (
                b'{"cmd":"ping"}\n'
                b"not json at all\n"
                b'{"cmd":"dance"}\n'
                b"[]\n"
                b'{"cmd":"ping"}\n'
            )
            responses = await exchange(port, payload, 5)
            assert responses[0] == {"ok": True}
            assert responses[1]["ok"] is False
            assert responses[1]["error"] == "invalid_json"
            assert responses[2]["error"] == "unknown_command"
            assert responses[3]["error"] == "invalid_request"
            assert responses[4] == {"ok": True}

    asyncio.run(scenario())


def test_single_recording_enforced_and_stop_returns_transcript() -> None:
    async def scenario() -> None:
        async with running_daemon() as (_daemon, port, transcriber, recorder):
            responses = await exchange(
                port,
                (
                    b'{"cmd":"record_start"}\n'
                    b'{"cmd":"record_start"}\n'
                    b'{"cmd":"record_stop"}\n'
                    b'{"cmd":"record_stop"}\n'
                ),
                4,
            )
            assert responses[0] == {"ok": True}
            assert responses[1]["ok"] is False
            assert responses[1]["error"] == "already_recording"
            assert responses[2] == {
                "ok": True,
                "text": "नमस्ते hello",
                "language": "mixed",
                "duration_ms": 100,  # 1600 samples at 16 kHz
            }
            assert responses[3]["ok"] is False
            assert responses[3]["error"] == "not_recording"
            assert recorder.starts == 1 and recorder.stops == 1
            assert len(transcriber.calls) == 1
            assert transcriber.calls[0].shape == (1600,)

    asyncio.run(scenario())


def test_no_speech_returns_empty_text_without_loading_asr() -> None:
    recorder = FakeRecorder(audio=np.zeros(0, dtype=np.float32))

    async def scenario() -> None:
        async with running_daemon(recorder=recorder) as (_daemon, port, transcriber, _r):
            responses = await exchange(
                port,
                b'{"cmd":"record_start"}\n{"cmd":"record_stop"}\n',
                2,
            )
            assert responses[0] == {"ok": True}
            assert responses[1] == {
                "ok": True,
                "text": "",
                "language": "ne",
                "duration_ms": 0,
            }
            assert transcriber.calls == []

    asyncio.run(scenario())


def test_transcription_failure_returns_error_and_daemon_recovers() -> None:
    transcriber = FakeTranscriber(error=ASRError("model exploded"))

    async def scenario() -> None:
        async with running_daemon(transcriber=transcriber) as (_daemon, port, _t, _r):
            responses = await exchange(
                port,
                (
                    b'{"cmd":"record_start"}\n'
                    b'{"cmd":"record_stop"}\n'
                    b'{"cmd":"ping"}\n'
                    b'{"cmd":"record_start"}\n'
                    b'{"cmd":"record_stop"}\n'
                ),
                5,
            )
            assert responses[0] == {"ok": True}
            assert responses[1]["ok"] is False
            assert responses[1]["error"] == "transcription_failed"
            assert "model exploded" in responses[1]["message"]
            assert responses[2] == {"ok": True}
            assert responses[3] == {"ok": True}
            assert responses[4]["error"] == "transcription_failed"
            assert len(transcriber.calls) == 2

    asyncio.run(scenario())


def test_capture_failure_returns_actionable_error() -> None:
    recorder = FakeRecorder(
        start_error=AudioCaptureError(
            "PortAudio shared library is not available. Fix: sudo apt install -y libportaudio2"
        )
    )

    async def scenario() -> None:
        async with running_daemon(recorder=recorder) as (daemon, port, _t, _r):
            responses = await exchange(
                port,
                b'{"cmd":"record_start"}\n{"cmd":"record_stop"}\n',
                2,
            )
            assert responses[0]["ok"] is False
            assert responses[0]["error"] == "audio_unavailable"
            assert "libportaudio2" in responses[0]["message"]
            assert responses[1]["error"] == "not_recording"
            assert daemon.recording is False

    asyncio.run(scenario())


def test_oversized_line_gets_error_and_closes_connection() -> None:
    async def scenario() -> None:
        async with running_daemon() as (_daemon, port, _t, _r):
            payload = b"x" * (protocol.MAX_LINE_BYTES + 1000) + b"\n"
            responses = await exchange(port, payload, 1)
            assert responses[0]["ok"] is False
            assert responses[0]["error"] == "message_too_large"

    asyncio.run(scenario())


def test_final_unterminated_line_is_processed_before_eof() -> None:
    async def scenario() -> None:
        async with running_daemon() as (_daemon, port, _t, _r):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b'{"cmd":"ping"}')
            await writer.drain()
            writer.write_eof()
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            assert json.loads(line) == {"ok": True}
            rest = await asyncio.wait_for(reader.read(), timeout=5)
            assert rest == b""
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    asyncio.run(scenario())


def test_ping_works_while_slow_transcription_runs() -> None:
    async def scenario() -> None:
        transcriber = FakeTranscriber(delay=0.5)
        async with running_daemon(transcriber=transcriber) as (_daemon, port, _t, _r):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b'{"cmd":"record_start"}\n{"cmd":"record_stop"}\n')
            await writer.drain()
            first = json.loads(await asyncio.wait_for(reader.readline(), timeout=5))
            assert first == {"ok": True}
            # record_stop response is pending in the worker thread; ping on a
            # second connection must be answered immediately.
            started = time.monotonic()
            pong = await exchange(port, b'{"cmd":"ping"}\n', 1)
            elapsed = time.monotonic() - started
            assert pong == [{"ok": True}]
            assert elapsed < 0.4
            stop_response = json.loads(
                await asyncio.wait_for(reader.readline(), timeout=5)
            )
            assert stop_response["text"] == "नमस्ते hello"
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    asyncio.run(scenario())


def test_shutdown_command_stops_server_and_releases_port() -> None:
    async def scenario() -> None:
        transcriber = FakeTranscriber()
        recorder = FakeRecorder()
        daemon = ASRDaemon(
            port=0,
            transcriber=transcriber,
            recorder_factory=lambda: recorder,
        )
        task = asyncio.create_task(daemon.serve_forever())
        for _ in range(200):
            if daemon.bound_port:
                break
            await asyncio.sleep(0.01)
        port = daemon.bound_port
        assert port is not None

        # Start a recording so shutdown has something to clean up.
        first = await exchange(
            port, b'{"cmd":"record_start"}\n{"cmd":"shutdown"}\n', 2
        )
        assert first[0] == {"ok": True}
        assert first[1] == {"ok": True, "shutting_down": True}
        await asyncio.wait_for(task, timeout=5)
        assert recorder.aborts == 1
        assert daemon._server is None

        # Port is released: a new socket can bind it immediately.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        finally:
            sock.close()

    asyncio.run(scenario())


def test_shutdown_completes_with_idle_client_connection_open() -> None:
    """An idle debug client (e.g. nc) must not block protocol shutdown."""

    async def scenario() -> None:
        daemon = ASRDaemon(
            port=0, transcriber=FakeTranscriber(), recorder_factory=FakeRecorder
        )
        task = asyncio.create_task(daemon.serve_forever())
        for _ in range(200):
            if daemon.bound_port:
                break
            await asyncio.sleep(0.01)
        port = daemon.bound_port
        assert port is not None

        # Idle client that sends ping and keeps the connection open.
        idle_reader, idle_writer = await asyncio.open_connection("127.0.0.1", port)
        idle_writer.write(b'{"cmd":"ping"}\n')
        await idle_writer.drain()
        assert json.loads(await asyncio.wait_for(idle_reader.readline(), 2)) == {
            "ok": True
        }

        # A second connection requests shutdown while the first stays open.
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b'{"cmd":"shutdown"}\n')
        await writer.drain()
        response = json.loads(await asyncio.wait_for(reader.readline(), 2))
        assert response == {"ok": True, "shutting_down": True}
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()

        started = time.monotonic()
        await asyncio.wait_for(task, timeout=5)
        assert time.monotonic() - started < 5.0
        assert daemon._server is None

        # The idle connection was closed by the server during shutdown.
        assert await asyncio.wait_for(idle_reader.read(1), 2) == b""
        idle_writer.close()
        with contextlib.suppress(Exception):
            await idle_writer.wait_closed()

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        finally:
            sock.close()

    asyncio.run(scenario())


def test_signal_style_request_shutdown_stops_server() -> None:
    async def scenario() -> None:
        daemon = ASRDaemon(
            port=0, transcriber=FakeTranscriber(), recorder_factory=FakeRecorder
        )
        task = asyncio.create_task(daemon.serve_forever())
        for _ in range(200):
            if daemon.bound_port:
                break
            await asyncio.sleep(0.01)
        daemon.request_shutdown("test signal")
        await asyncio.wait_for(task, timeout=5)
        assert daemon._server is None

    asyncio.run(scenario())
