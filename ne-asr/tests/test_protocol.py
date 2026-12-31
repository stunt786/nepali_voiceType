"""Tests for the line-delimited JSON protocol (valid and invalid messages)."""

from __future__ import annotations

import json

import pytest

from ne_asr import protocol
from ne_asr.protocol import (
    MAX_LINE_BYTES,
    VALID_COMMANDS,
    ProtocolError,
    encode_message,
    error_response,
    no_partial_response,
    ok_response,
    parse_request,
    partial_response,
    transcript_response,
    validate_language_label,
)


@pytest.mark.parametrize("cmd", sorted(VALID_COMMANDS))
def test_every_documented_command_parses(cmd: str) -> None:
    message = parse_request(json.dumps({"cmd": cmd}))
    assert message["cmd"] == cmd


def test_parse_accepts_bytes_and_str_and_strips_newlines() -> None:
    assert parse_request(b'{"cmd":"ping"}\n') == {"cmd": "ping"}
    assert parse_request('{"cmd":"record_start"}\r\n') == {"cmd": "record_start"}
    assert parse_request('  {"cmd":"shutdown"}  ') == {"cmd": "shutdown"}


def test_parse_preserves_extra_fields() -> None:
    assert parse_request(b'{"cmd":"ping","id":7}') == {"cmd": "ping", "id": 7}


def test_encode_is_single_utf8_line_without_ascii_escaping() -> None:
    encoded = encode_message(
        transcript_response("नमस्ते hello", "mixed", 1234)
    )
    assert encoded.endswith(b"\n")
    assert encoded.count(b"\n") == 1
    assert "नमस्ते".encode("utf-8") in encoded
    decoded = json.loads(encoded.decode("utf-8"))
    assert decoded == {
        "ok": True,
        "text": "नमस्ते hello",
        "language": "mixed",
        "duration_ms": 1234,
    }


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (b"", "empty_message"),
        (b"   \n", "empty_message"),
        (b"not json\n", "invalid_json"),
        (b'{"cmd":}\n', "invalid_json"),
        (b"[]\n", "invalid_request"),
        (b'"ping"\n', "invalid_request"),
        (b"42\n", "invalid_request"),
        (b"{}\n", "missing_command"),
        (b'{"cmd":""}\n', "missing_command"),
        (b'{"cmd":123}\n', "missing_command"),
        (b'{"cmd":null}\n', "missing_command"),
        (b'{"cmd":"dance"}\n', "unknown_command"),
        (b'{"cmd":"PING"}\n', "unknown_command"),
    ],
)
def test_invalid_requests_raise_protocol_errors(payload: bytes, code: str) -> None:
    with pytest.raises(ProtocolError) as excinfo:
        parse_request(payload)
    assert excinfo.value.code == code
    assert excinfo.value.message


def test_invalid_utf8_is_rejected() -> None:
    with pytest.raises(ProtocolError) as excinfo:
        parse_request(b'{"cmd":"\xff"}\n')
    assert excinfo.value.code == "invalid_encoding"


def test_oversized_lines_are_rejected() -> None:
    big_bytes = b'{"cmd":"ping","pad":"' + b"x" * MAX_LINE_BYTES + b'"}'
    with pytest.raises(ProtocolError) as excinfo:
        parse_request(big_bytes)
    assert excinfo.value.code == "message_too_large"

    with pytest.raises(ProtocolError) as excinfo:
        parse_request(big_bytes.decode("utf-8"))
    assert excinfo.value.code == "message_too_large"


def test_non_text_request_is_rejected() -> None:
    with pytest.raises(ProtocolError) as excinfo:
        parse_request(123)  # type: ignore[arg-type]
    assert excinfo.value.code == "invalid_request"


def test_ok_and_error_response_shapes() -> None:
    assert ok_response() == {"ok": True}
    assert ok_response(shutting_down=True) == {"ok": True, "shutting_down": True}
    assert error_response("not_recording", "nothing is recording") == {
        "ok": False,
        "error": "not_recording",
        "message": "nothing is recording",
    }


@pytest.mark.parametrize("language", ["ne", "en", "mixed"])
def test_transcript_response_accepts_documented_languages(language: str) -> None:
    response = transcript_response("text", language, 500)
    assert response == {
        "ok": True,
        "text": "text",
        "language": language,
        "duration_ms": 500,
    }
    assert protocol.validate_language_label(language) == language


def test_transcript_response_rejects_invalid_fields() -> None:
    with pytest.raises(ValueError):
        validate_language_label("nepali")
    with pytest.raises(ValueError):
        validate_language_label("")
    with pytest.raises(ValueError):
        transcript_response("text", "ne", -1)
    with pytest.raises(TypeError):
        transcript_response("text", "ne", True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        transcript_response("text", "ne", 12.5)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        transcript_response(None, "ne", 10)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        transcript_response("text", "mixed-ish", 10)


def test_empty_transcript_is_allowed_with_default_language() -> None:
    assert transcript_response("", protocol.DEFAULT_LANGUAGE, 0) == {
        "ok": True,
        "text": "",
        "language": "ne",
        "duration_ms": 0,
    }


def test_record_partial_is_a_documented_command() -> None:
    assert protocol.CMD_RECORD_PARTIAL in VALID_COMMANDS
    assert parse_request('{"cmd":"record_partial"}') == {
        "cmd": "record_partial"
    }


def test_partial_response_shape_and_validation() -> None:
    response = partial_response("नमस्ते", "ne", 1500, inference_s=2.3456)
    assert response == {
        "ok": True,
        "text": "नमस्ते",
        "language": "ne",
        "duration_ms": 1500,
        "partial": True,
        "inference_s": 2.346,
    }
    # Inference time defaults to 0 and is informational only.
    assert partial_response("x", "en", 10)["inference_s"] == 0.0

    with pytest.raises(ValueError):
        partial_response("x", "nepali", 10)
    with pytest.raises(ValueError):
        partial_response("x", "ne", -1)
    with pytest.raises(TypeError):
        partial_response("x", "ne", True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        partial_response("x", "ne", 10, inference_s="fast")  # type: ignore[arg-type]


def test_no_partial_response_shape() -> None:
    assert no_partial_response() == {"ok": True, "partial": False}
    assert "text" not in no_partial_response()
