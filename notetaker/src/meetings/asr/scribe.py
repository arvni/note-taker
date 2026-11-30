"""ElevenLabs Scribe over raw HTTP.

``POST /v1/speech-to-text`` (multipart). Word timestamps come back in seconds;
``speaker_id`` labels are only meaningful inside one request, which is why
names are attached later from the platform's speaker timeline (spec §5).

Zero retention (``enable_logging=false``) is an Enterprise-only switch. It is
sent whenever ``policy.asr.no_retention`` is on, and if the account cannot use
it the request fails loudly rather than silently falling back to logging.
"""

from __future__ import annotations

import logging
import math
import random
import time
from pathlib import Path

import httpx

from meetings.asr.base import (
    AsrResult,
    AsrWord,
    ProviderNotAvailable,
    TranscribeHints,
    TranscriptionError,
    normalise_language_code,
)
from meetings.config import ScribeSettings

logger = logging.getLogger(__name__)

_RETRYABLE = {408, 409, 425, 429, 500, 502, 503, 504}
_KEYTERM_MAX_LEN = 50
_KEYTERM_MAX_WORDS = 5
_KEYTERM_FORBIDDEN = set("<>{}[]\\")


def clean_keyterms(terms: list[str], limit: int = 100) -> list[str]:
    """Apply Scribe's keyterm rules. Over 100 terms raises the minimum billed
    duration, so the default limit stays at 100."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for term in terms:
        term = " ".join(term.split())
        if (
            not term
            or len(term) > _KEYTERM_MAX_LEN
            or len(term.split()) > _KEYTERM_MAX_WORDS
            or _KEYTERM_FORBIDDEN & set(term)
            or term.lower() in seen
        ):
            continue
        seen.add(term.lower())
        cleaned.append(term)
        if len(cleaned) >= limit:
            break
    return cleaned


def parse_response(payload: dict) -> AsrResult:
    words: list[AsrWord] = []
    for item in payload.get("words") or []:
        start, end = item.get("start"), item.get("end")
        if start is None or end is None:
            continue
        kind = {"word": "word", "spacing": "spacing", "audio_event": "event"}.get(
            item.get("type", "word"), "word"
        )
        logprob = item.get("logprob")
        words.append(
            AsrWord(
                text=item.get("text", ""),
                start_ms=int(round(float(start) * 1000)),
                end_ms=int(round(float(end) * 1000)),
                speaker=item.get("speaker_id"),
                confidence=math.exp(logprob) if isinstance(logprob, int | float) else None,
                kind=kind,
            )
        )
    return AsrResult(
        words=words,
        language=normalise_language_code(payload.get("language_code")),
        language_probability=payload.get("language_probability"),
        raw=payload,
    )


class ScribeTranscriber:
    name = "elevenlabs_scribe"

    def __init__(
        self,
        settings: ScribeSettings,
        *,
        model: str,
        no_retention: bool,
        client: httpx.Client | None = None,
        sleep=time.sleep,
    ) -> None:
        if not settings.api_key:
            raise ProviderNotAvailable("MEETINGS_SCRIBE__API_KEY is not set")
        self.settings = settings
        self.model = model
        self.no_retention = no_retention
        self._client = client or httpx.Client(
            base_url=settings.base_url, timeout=settings.timeout_seconds
        )
        self._sleep = sleep

    def _form(self, hints: TranscribeHints) -> dict:
        form: dict = {
            "model_id": self.model,
            "diarize": "true" if hints.diarize else "false",
            "timestamps_granularity": "word",
            "tag_audio_events": "false",
        }
        if hints.language:
            form["language_code"] = hints.language
            if hints.secondary_languages:
                form["secondary_language_codes"] = hints.secondary_languages
        if hints.num_speakers:
            form["num_speakers"] = str(hints.num_speakers)
        if hints.keyterms:
            form["keyterms"] = clean_keyterms(hints.keyterms)
        return form

    def transcribe(self, audio: Path, hints: TranscribeHints) -> AsrResult:
        params = {"enable_logging": "false"} if self.no_retention else {}
        headers = {"xi-api-key": self.settings.api_key}
        form = self._form(hints)
        last_error = "no attempt made"
        for attempt in range(self.settings.max_retries + 1):
            try:
                with audio.open("rb") as fh:
                    response = self._client.post(
                        "/v1/speech-to-text",
                        params=params,
                        headers=headers,
                        data=form,
                        files={"file": (audio.name, fh, "audio/flac")},
                    )
            except httpx.TransportError as exc:
                last_error = f"network error: {exc}"
            else:
                if response.status_code == 200:
                    return parse_response(response.json())
                last_error = f"HTTP {response.status_code}: {response.text[:300]}"
                if response.status_code not in _RETRYABLE:
                    raise TranscriptionError(last_error)
            if attempt < self.settings.max_retries:
                delay = min(60.0, 2.0 * (2**attempt)) + random.uniform(0, 1)
                logger.warning("scribe retry %d after %.1fs: %s", attempt + 1, delay, last_error)
                self._sleep(delay)
        raise TranscriptionError(last_error)
