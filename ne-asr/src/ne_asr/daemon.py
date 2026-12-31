"""asyncio TCP daemon owning microphone capture and faster-whisper inference.

Listens on 127.0.0.1 only (default port 8765) and speaks the line-delimited
JSON protocol from :mod:`ne_asr.protocol`. The model is loaded lazily on the
first transcription, so an idle daemon that has never recorded stays well
below the 800 MB idle-memory budget.

Run with ``python -m ne_asr.daemon`` or ``ne-asr-daemon``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import time
from typing import Any, Callable

from ne_asr import config, protocol
from ne_asr.audio import AudioCaptureError, AudioRecorder
from ne_asr.asr import ASRError, Transcriber
from ne_asr.config import ConfigError, ModelResolutionError, server_port

LOGGER = logging.getLogger("ne_asr.daemon")

RecorderFactory = Callable[[], AudioRecorder]


class ASRDaemon:
    """Protocol server + recording state machine.

    Parameters exist so tests can inject a fake recorder/transcriber; production
    code uses the defaults.
    """

    def __init__(
        self,
        *,
        port: int = config.DEFAULT_PORT,
        transcriber: Any | None = None,
        recorder_factory: RecorderFactory = AudioRecorder,
    ) -> None:
        # Port 0 requests an ephemeral port (used by headless tests).
        if not 0 <= port <= 65535:
            raise ConfigError(f"port must be between 0 and 65535, got {port}")
        self.port = port
        self.host = config.HOST  # loopback only, never overridable
        self._transcriber = transcriber if transcriber is not None else Transcriber()
        self._recorder_factory = recorder_factory
        self._recorder: Any | None = None
        self._recording = False
        self._record_started_at: float | None = None
        self._server: asyncio.AbstractServer | None = None
        self._shutting_down = False
        self._shutdown_event = asyncio.Event()
        self._inference_lock = asyncio.Lock()
        self._client_tasks: set[asyncio.Task[Any]] = set()

    # -- lifecycle ---------------------------------------------------------

    @property
    def bound_port(self) -> int | None:
        if self._server is None or not self._server.sockets:
            return None
        return int(self._server.sockets[0].getsockname()[1])

    @property
    def recording(self) -> bool:
        return self._recording

    def _get_recorder(self) -> Any:
        if self._recorder is None:
            self._recorder = self._recorder_factory()
        return self._recorder

    def _client_connected(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._client_tasks.add(task)
        task.add_done_callback(self._client_tasks.discard)

    async def start(self) -> None:
        """Bind 127.0.0.1:<port> and start accepting connections."""
        if self._server is not None:
            raise RuntimeError("ASRDaemon is already started")
        self._shutdown_event.clear()
        self._shutting_down = False
        self._server = await asyncio.start_server(
            self._client_connected,
            host=self.host,
            port=self.port,
            limit=protocol.MAX_LINE_BYTES,
        )
        LOGGER.info(
            "asr-daemon listening on %s:%d (model loads lazily on first use)",
            self.host,
            self.bound_port,
        )

    def request_shutdown(self, reason: str = "requested") -> None:
        """Ask the server loop to exit (signal handler, shutdown cmd, tests)."""
        LOGGER.info("Shutdown requested (%s)", reason)
        self._shutting_down = True
        self._shutdown_event.set()

    async def shutdown(self) -> None:
        """Close the listen socket, stop clients, and release the microphone."""
        server, self._server = self._server, None
        if server is not None:
            # Only stop accepting here. Since Python 3.12
            # ``Server.wait_closed()`` also waits for every active client
            # connection to finish, so awaiting it before cancelling idle
            # client handlers (e.g. a debug ``nc`` session) would deadlock
            # shutdown forever. Wait for clients first, then for the server.
            server.close()
        current = asyncio.current_task()
        pending = [task for task in self._client_tasks if task is not current]
        if pending:
            done, still_pending = await asyncio.wait(pending, timeout=2.0)
            for task in still_pending:
                task.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)
            for task in done:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    task.result()
        if server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), timeout=2.0)
        if self._recording and self._recorder is not None:
            with contextlib.suppress(Exception):
                self._recorder.abort()
        self._recording = False
        self._record_started_at = None
        self._shutdown_event.set()
        LOGGER.info("asr-daemon stopped; listen socket released")

    async def serve_forever(self) -> None:
        """Run until shutdown command, SIGINT, or SIGTERM; then clean up."""
        loop = asyncio.get_running_loop()
        installed: list[int] = []
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(
                    sig, self.request_shutdown, sig.name
                )
                installed.append(sig)
            except (NotImplementedError, RuntimeError):
                pass  # e.g. Windows: KeyboardInterrupt handled by main()
        try:
            await self.start()
            await self._shutdown_event.wait()
        finally:
            for sig in installed:
                with contextlib.suppress(NotImplementedError, RuntimeError):
                    loop.remove_signal_handler(sig)
            await self.shutdown()

    # -- connection handling -----------------------------------------------

    async def _send(
        self, writer: asyncio.StreamWriter, response: dict[str, Any]
    ) -> None:
        writer.write(protocol.encode_message(response))
        await writer.drain()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                eof = False
                try:
                    raw = await reader.readuntil(b"\n")
                except asyncio.IncompleteReadError as exc:
                    raw = exc.partial
                    if not raw.strip():
                        break
                    eof = True  # process final unterminated line, then close
                except asyncio.LimitOverrunError:
                    with contextlib.suppress(ConnectionError, OSError):
                        await self._send(
                            writer,
                            protocol.error_response(
                                "message_too_large",
                                f"Request exceeds the {protocol.MAX_LINE_BYTES}-byte line limit.",
                            ),
                        )
                    break
                except (ConnectionError, OSError):
                    break

                try:
                    message = protocol.parse_request(raw)
                except protocol.ProtocolError as exc:
                    response = protocol.error_response(exc.code, exc.message)
                else:
                    response = await self._dispatch(message)

                try:
                    await self._send(writer, response)
                except (ConnectionError, OSError):
                    break

                if self._shutting_down:
                    self._shutdown_event.set()
                    break
                if eof:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - never crash the server
            LOGGER.exception("Unhandled connection error: %s", exc)
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _dispatch(self, message: dict[str, Any]) -> dict[str, Any]:
        cmd = message["cmd"]
        if cmd == protocol.CMD_PING:
            return protocol.ok_response()
        if cmd == protocol.CMD_RECORD_START:
            return self._handle_record_start()
        if cmd == protocol.CMD_RECORD_STOP:
            return await self._handle_record_stop()
        if cmd == protocol.CMD_SHUTDOWN:
            self.request_shutdown("protocol shutdown command")
            return protocol.ok_response(shutting_down=True)
        # parse_request() already rejects unknown commands; defensive fallback:
        return protocol.error_response("unknown_command", f"Unknown command {cmd!r}.")

    # -- commands ----------------------------------------------------------

    def _handle_record_start(self) -> dict[str, Any]:
        if self._shutting_down:
            return protocol.error_response(
                "shutting_down", "Daemon is shutting down; cannot start recording."
            )
        if self._recording:
            return protocol.error_response(
                "already_recording",
                "A recording is already in progress. Send record_stop before record_start.",
            )
        recorder = self._get_recorder()
        try:
            recorder.start()
        except AudioCaptureError as exc:
            LOGGER.error("record_start failed: %s", exc)
            return protocol.error_response("audio_unavailable", str(exc))
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Unexpected error while starting capture")
            return protocol.error_response(
                "audio_error", f"Could not start recording: {exc}"
            )
        self._recording = True
        self._record_started_at = time.monotonic()
        LOGGER.info("Recording started")
        return protocol.ok_response()

    async def _handle_record_stop(self) -> dict[str, Any]:
        if not self._recording or self._recorder is None:
            return protocol.error_response(
                "not_recording",
                "No recording is in progress. Send record_start before record_stop.",
            )
        self._recording = False
        held_ms = (
            int(round((time.monotonic() - self._record_started_at) * 1000))
            if self._record_started_at is not None
            else None
        )
        self._record_started_at = None
        recorder = self._recorder
        try:
            trimmed = recorder.stop_and_trim()
        except AudioCaptureError as exc:
            LOGGER.error("record_stop failed: %s", exc)
            return protocol.error_response("audio_unavailable", str(exc))
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Unexpected error while stopping capture")
            return protocol.error_response(
                "audio_error", f"Could not stop recording: {exc}"
            )

        if trimmed is None or getattr(trimmed, "size", 0) == 0:
            LOGGER.info(
                "Recording stopped after %s ms of key-hold: no speech detected; returning empty text",
                held_ms,
            )
            return protocol.transcript_response(
                "", protocol.DEFAULT_LANGUAGE, 0
            )

        sample_rate = int(getattr(recorder, "sample_rate", 16000))
        duration_ms = int(round(trimmed.size * 1000 / sample_rate))
        LOGGER.info(
            "Recording stopped: %.2fs of speech (key held %s ms); transcribing",
            duration_ms / 1000.0,
            held_ms,
        )
        try:
            async with self._inference_lock:
                text, info = await asyncio.to_thread(
                    self._transcriber.transcribe, trimmed
                )
        except (ASRError, ModelResolutionError) as exc:
            LOGGER.error("Transcription failed: %s", exc)
            return protocol.error_response("transcription_failed", str(exc))
        except Exception as exc:  # noqa: BLE001
            LOGGER.exception("Unexpected transcription failure")
            return protocol.error_response(
                "transcription_failed", f"{type(exc).__name__}: {exc}"
            )

        language = info.get("language_label") if isinstance(info, dict) else None
        if language not in protocol.LANGUAGE_LABELS:
            language = protocol.DEFAULT_LANGUAGE
        if not isinstance(text, str):
            text = str(text)
        text = text.strip()
        if not text:
            language = protocol.DEFAULT_LANGUAGE
        LOGGER.info(
            "Transcription complete: language=%s duration_ms=%d chars=%d",
            language,
            duration_ms,
            len(text),
        )
        return protocol.transcript_response(text, language, duration_ms)


async def _serve(port: int) -> None:
    daemon = ASRDaemon(port=port)
    await daemon.serve_forever()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ne-asr-daemon",
        description=(
            "Offline Nepali/English dictation ASR daemon. Listens on "
            f"{config.HOST}:<port> for line-delimited JSON commands."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"TCP port on {config.HOST} (default: $NE_ASR_PORT or {config.DEFAULT_PORT}).",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Enable debug logging."
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        port = args.port if args.port is not None else server_port()
        if not 1 <= port <= 65535:
            raise ConfigError(f"port must be between 1 and 65535, got {port}")
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        asyncio.run(_serve(port))
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        print(
            f"error: could not listen on {config.HOST}:{port}: {exc}. "
            f"Is another daemon already running? Check: ss -ltnp | grep {port}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
