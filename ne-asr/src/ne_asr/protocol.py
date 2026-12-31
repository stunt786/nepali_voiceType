"""Newline-delimited JSON protocol between the injector and asr-daemon.

Every message is one UTF-8 JSON object per line (``\\n``-terminated), so the
socket can be driven by hand with ``nc``::

    printf '{"cmd":"ping"}\\n' | nc 127.0.0.1 8765

Requests
--------
``{"cmd": "ping"}``
    -> ``{"ok": true}``
``{"cmd": "record_start"}``
    -> ``{"ok": true}``
``{"cmd": "record_stop"}``
    -> ``{"ok": true, "text": "...", "language": "ne|en|mixed", "duration_ms": N}``
``{"cmd": "record_partial"}``
    -> ``{"ok": true, "partial": true, "text": "...", "language": "ne|en|mixed", "duration_ms": N}``
    while a recording is in progress and a live pass has finished, otherwise
    ``{"ok": true, "partial": false}``. This is how the UI shows realtime
    transcript updates while the user is still speaking.
``{"cmd": "shutdown"}``
    -> ``{"ok": true, "shutting_down": true}`` then the daemon exits.

Errors
------
``{"ok": false, "error": "<code>", "message": "<human readable>"}``

``language`` is ``mixed`` when the transcript contains both Devanagari and
Latin scripts, ``ne`` for Devanagari-only text, and ``en`` for Latin-only text.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

MAX_LINE_BYTES = 64 * 1024

CMD_PING = "ping"
CMD_RECORD_START = "record_start"
CMD_RECORD_STOP = "record_stop"
CMD_RECORD_PARTIAL = "record_partial"
CMD_SHUTDOWN = "shutdown"
VALID_COMMANDS: frozenset[str] = frozenset(
    {CMD_PING, CMD_RECORD_START, CMD_RECORD_STOP, CMD_RECORD_PARTIAL, CMD_SHUTDOWN}
)

LANGUAGE_LABELS: frozenset[str] = frozenset({"ne", "en", "mixed"})
DEFAULT_LANGUAGE = "ne"


class ProtocolError(ValueError):
    """Invalid request line; ``code`` is machine-readable, ``message`` is for humans."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def encode_message(message: Mapping[str, Any]) -> bytes:
    """Serialize one response/request object as a UTF-8 JSON line."""
    text = json.dumps(dict(message), ensure_ascii=False, separators=(",", ":"))
    return (text + "\n").encode("utf-8")


def parse_request(data: str | bytes) -> dict[str, Any]:
    """Validate one request line and return the decoded object.

    Raises :class:`ProtocolError` with an actionable ``code``/``message`` for
    malformed input. Trailing CR/LF is ignored.
    """
    if isinstance(data, bytes):
        if len(data) > MAX_LINE_BYTES:
            raise ProtocolError(
                "message_too_large",
                f"Request exceeds the {MAX_LINE_BYTES}-byte line limit.",
            )
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError(
                "invalid_encoding", "Request is not valid UTF-8."
            ) from exc
    elif isinstance(data, str):
        if len(data.encode("utf-8")) > MAX_LINE_BYTES:
            raise ProtocolError(
                "message_too_large",
                f"Request exceeds the {MAX_LINE_BYTES}-byte line limit.",
            )
        text = data
    else:
        raise ProtocolError(
            "invalid_request", "Request must be a JSON string or bytes line."
        )

    line = text.strip()
    if not line:
        raise ProtocolError("empty_message", "Request line is empty.")

    try:
        obj = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ProtocolError(
            "invalid_json", f"Request is not valid JSON: {exc.msg} (column {exc.colno})."
        ) from exc

    if not isinstance(obj, dict):
        raise ProtocolError(
            "invalid_request", "Request must be a JSON object such as {\"cmd\":\"ping\"}."
        )

    cmd = obj.get("cmd")
    if not isinstance(cmd, str) or not cmd:
        raise ProtocolError(
            "missing_command", 'Request must contain a non-empty string "cmd" field.'
        )
    if cmd not in VALID_COMMANDS:
        allowed = ", ".join(sorted(VALID_COMMANDS))
        raise ProtocolError(
            "unknown_command", f"Unknown command {cmd!r}. Supported commands: {allowed}."
        )
    return obj


def ok_response(**fields: Any) -> dict[str, Any]:
    """Build a success response."""
    response: dict[str, Any] = {"ok": True}
    response.update(fields)
    return response


def error_response(code: str, message: str) -> dict[str, Any]:
    """Build an error response."""
    return {"ok": False, "error": code, "message": message}


def validate_language_label(value: str) -> str:
    if value not in LANGUAGE_LABELS:
        allowed = ", ".join(sorted(LANGUAGE_LABELS))
        raise ValueError(f"language must be one of {allowed}; got {value!r}")
    return value


def transcript_response(
    text: str, language: str, duration_ms: int
) -> dict[str, Any]:
    """Build the ``record_stop`` success response (validates field types)."""
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    validate_language_label(language)
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, int):
        raise TypeError("duration_ms must be an integer")
    if duration_ms < 0:
        raise ValueError("duration_ms must be non-negative")
    return {
        "ok": True,
        "text": text,
        "language": language,
        "duration_ms": duration_ms,
    }


def partial_response(
    text: str, language: str, duration_ms: int, *, inference_s: float = 0.0
) -> dict[str, Any]:
    """Build a ``record_partial`` response holding a live transcript preview.

    Same field validation as :func:`transcript_response`; ``inference_s`` is
    the wall-clock time the live pass took (informational only).
    """
    response = transcript_response(text, language, duration_ms)
    response["partial"] = True
    if isinstance(inference_s, bool) or not isinstance(inference_s, (int, float)):
        raise TypeError("inference_s must be a number")
    response["inference_s"] = round(float(inference_s), 3)
    return response


def no_partial_response() -> dict[str, Any]:
    """Build a ``record_partial`` response with nothing to show yet."""
    return {"ok": True, "partial": False}
