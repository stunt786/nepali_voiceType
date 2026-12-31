"""ASR smoke test on the bundled Nepali/English code-switched fixture.

This test loads the real CTranslate2 model (CPU, int8) through the model
resolver. Run it with the project venv:

    .venv/bin/pytest tests/test_asr_smoke.py -s

The fixture can be replaced with a real recording of the user saying a mixed
sentence such as "म आज office जान्छु"; see README.md.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from ne_asr import config
from ne_asr.asr import (
    SAMPLE_RATE,
    Transcriber,
    classify_language,
    load_wav_16k_mono,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sample_nepali_mixed.wav"


def test_classify_language_labels() -> None:
    assert classify_language("म आज office जान्छु", "ne") == "mixed"
    assert classify_language("म आज", "ne") == "ne"
    assert classify_language("Hello world", "en") == "en"
    assert classify_language("123", "ne") == "ne"
    assert classify_language("123", "fr") == "ne"


def test_empty_audio_returns_empty_without_loading_model() -> None:
    def exploding_resolver(*_args, **_kwargs):
        raise AssertionError("model must not be resolved for empty audio")

    engine = Transcriber(resolver=exploding_resolver)
    text, info = engine.transcribe(np.zeros(0, dtype=np.float32))
    assert text == ""
    assert info["language_label"] == "ne"
    assert info["duration_ms"] == 0
    assert engine.loaded is False


def test_fixture_exists_and_is_16k_mono_float32() -> None:
    assert FIXTURE.is_file(), (
        f"Missing fixture {FIXTURE}. See README.md for how to add real audio."
    )
    audio = load_wav_16k_mono(FIXTURE)
    assert audio.dtype == np.float32
    assert audio.ndim == 1
    duration = audio.size / SAMPLE_RATE
    assert 2.0 <= duration <= 8.0
    assert float(np.max(np.abs(audio))) > 0.01, "fixture is silent"


@pytest.mark.smoke
def test_transcribe_fixture_produces_non_empty_mixed_script_text() -> None:
    audio = load_wav_16k_mono(FIXTURE)
    engine = Transcriber()
    text, info = engine.transcribe(audio)

    print(f"\nTranscript: {text}")
    print(f"Info: {info}")

    assert text.strip(), "transcript must not be empty"
    assert any(
        "\u0900" <= ch <= "\u097f" or ch.isascii() and ch.isalpha() for ch in text
    ), "transcript must contain Devanagari or Latin letters"
    assert info["language_label"] in {"ne", "en", "mixed"}
    assert info["inference_s"] > 0
    assert engine.loaded
    assert engine.resolution is not None
    assert engine.resolution.source in {"env", "huggingface"}
