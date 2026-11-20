"""ElevenLabs Scribe client: request shape, response parsing, retries."""

from __future__ import annotations

import math

import httpx
import pytest

from meetings.asr.base import (
    ProviderNotAvailable,
    TranscribeHints,
    TranscriptionError,
    normalise_language_code,
)
from meetings.asr.scribe import ScribeTranscriber, clean_keyterms, parse_response
from meetings.config import ScribeSettings

RESPONSE = {
    "language_code": "fas",
    "language_probability": 0.91,
    "text": "سلام CBC",
    "words": [
        {
            "text": "سلام",
            "start": 0.12,
            "end": 0.6,
            "type": "word",
            "speaker_id": "speaker_0",
            "logprob": -0.1,
        },
        {
            "text": " ",
            "start": 0.6,
            "end": 0.7,
            "type": "spacing",
            "speaker_id": "speaker_0",
            "logprob": 0.0,
        },
        {
            "text": "CBC",
            "start": 0.7,
            "end": 1.1,
            "type": "word",
            "speaker_id": "speaker_0",
            "logprob": -0.5,
        },
        {
            "text": "(laughter)",
            "start": 1.2,
            "end": 1.5,
            "type": "audio_event",
            "speaker_id": None,
            "logprob": 0.0,
        },
        {"text": "x", "start": None, "end": None, "type": "word", "logprob": -1.0},
    ],
}


def test_parse_response_converts_seconds_and_logprob():
    result = parse_response(RESPONSE)
    assert result.language == "fa"
    assert result.language_probability == 0.91
    assert [w.kind for w in result.words] == ["word", "spacing", "word", "event"]
    first = result.words[0]
    assert (first.start_ms, first.end_ms, first.speaker) == (120, 600, "speaker_0")
    assert first.confidence == pytest.approx(math.exp(-0.1))


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("eng", "en"),
        ("fas", "fa"),
        ("ara", "ar"),
        ("afb", "ar"),
        ("ar-OM", "ar"),
        ("fa", "fa"),
        (None, None),
    ],
)
def test_language_codes_normalise(code, expected):
    assert normalise_language_code(code) == expected


def test_keyterms_follow_scribe_rules():
    terms = [
        "CBC",
        "cbc",
        "HbA1c",
        "x" * 51,
        "one two three four five six",
        "bad[term]",
        "  Vitamin   D ",
    ]
    assert clean_keyterms(terms) == ["CBC", "HbA1c", "Vitamin D"]
    assert len(clean_keyterms([f"t{i}" for i in range(500)])) == 100


def _transcriber(handler, **kwargs) -> ScribeTranscriber:
    client = httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(handler))
    return ScribeTranscriber(
        ScribeSettings(api_key="k", max_retries=2),
        model="scribe_v3",
        no_retention=kwargs.get("no_retention", True),
        client=client,
        sleep=lambda _s: None,
    )


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "0000.flac"
    path.write_bytes(b"fLaC fake")
    return path


def test_request_shape(audio):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers["xi-api-key"]
        seen["body"] = request.content.decode("latin-1")
        return httpx.Response(200, json=RESPONSE)

    hints = TranscribeHints(language="fa", secondary_languages=["en", "ar"], keyterms=["CBC"])
    _transcriber(handler).transcribe(audio, hints)
    assert seen["url"].startswith("https://api.test/v1/speech-to-text")
    assert "enable_logging=false" in seen["url"]  # zero retention requested
    assert seen["key"] == "k"
    body = seen["body"]
    for field in (
        "model_id",
        "diarize",
        "timestamps_granularity",
        "language_code",
        "keyterms",
        "file",
    ):
        assert f'name="{field}"' in body
    assert "scribe_v3" in body


def test_no_retention_off_omits_flag(audio):
    urls = []

    def handler(request):
        urls.append(str(request.url))
        return httpx.Response(200, json=RESPONSE)

    _transcriber(handler, no_retention=False).transcribe(audio, TranscribeHints())
    assert "enable_logging" not in urls[0]


def test_retries_rate_limit_then_succeeds(audio):
    calls = []

    def handler(request):
        calls.append(1)
        return (
            httpx.Response(429, text="slow down")
            if len(calls) < 3
            else httpx.Response(200, json=RESPONSE)
        )

    result = _transcriber(handler).transcribe(audio, TranscribeHints())
    assert len(calls) == 3 and result.language == "fa"


def test_gives_up_after_retries(audio):
    def handler(request):
        return httpx.Response(503, text="down")

    with pytest.raises(TranscriptionError, match="503"):
        _transcriber(handler).transcribe(audio, TranscribeHints())


def test_client_error_is_not_retried(audio):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401, text="bad key")

    with pytest.raises(TranscriptionError, match="401"):
        _transcriber(handler).transcribe(audio, TranscribeHints())
    assert len(calls) == 1


def test_missing_key_is_reported():
    with pytest.raises(ProviderNotAvailable):
        ScribeTranscriber(ScribeSettings(api_key=""), model="scribe_v3", no_retention=True)
