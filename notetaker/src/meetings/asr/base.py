"""Provider-neutral transcription types (spec §4.3).

Every provider returns the same shape, so switching from Scribe to Azure or
Gemini is a config change. Times here are milliseconds **relative to the chunk**;
:mod:`meetings.asr.stitch` moves them onto the meeting clock.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


class TranscriptionError(RuntimeError):
    """The provider did not return a usable transcript for this chunk."""


class ProviderNotAvailable(TranscriptionError):
    """The configured provider is not implemented or not configured."""


@dataclass(slots=True)
class AsrWord:
    text: str
    start_ms: int
    end_ms: int
    speaker: str | None = None  # label inside this chunk only, e.g. "speaker_0"
    confidence: float | None = None  # 0..1
    kind: str = "word"  # word | spacing | event


@dataclass(slots=True)
class AsrResult:
    words: list[AsrWord]
    language: str | None = None  # 2-letter code
    language_probability: float | None = None
    raw: dict = field(default_factory=dict)


@dataclass(slots=True)
class TranscribeHints:
    language: str | None = None  # 2-letter, or None for auto
    secondary_languages: list[str] = field(default_factory=list)
    keyterms: list[str] = field(default_factory=list)
    diarize: bool = True
    num_speakers: int | None = None


class Transcriber(Protocol):
    name: str

    def transcribe(self, audio: Path, hints: TranscribeHints) -> AsrResult: ...


_LANG3 = {
    "eng": "en",
    "fas": "fa",
    "per": "fa",
    "pes": "fa",
    "prs": "fa",
    "ara": "ar",
    "arb": "ar",
    "afb": "ar",  # Gulf Arabic
    "acx": "ar",  # Omani Arabic
    "ars": "ar",  # Najdi Arabic
    "acw": "ar",  # Hijazi Arabic
}


def normalise_language_code(code: str | None) -> str | None:
    """ISO-639-3 or locale ("ar-OM") → 2-letter code."""
    if not code:
        return None
    code = code.strip().lower().replace("_", "-")
    base = code.split("-")[0]
    if len(base) == 3:
        return _LANG3.get(base, base)
    return base
