"""Choose and build the transcription provider for a meeting.

Meetings flagged ``sensitive`` only ever go to ``policy.asr.sensitive_provider``.
When that is ``null`` such a meeting is not transcribed at all (spec §4.2, §8).
"""

from __future__ import annotations

from meetings.asr.base import ProviderNotAvailable, TranscribeHints, Transcriber
from meetings.config import MeetingsPolicy, Settings
from meetings.models import Meeting


class SensitiveMeetingBlocked(RuntimeError):
    """No provider is approved for meetings flagged sensitive."""


def is_sensitive(text: str | None, keywords: list[str]) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return any(keyword.lower() in lowered for keyword in keywords)


def provider_for(meeting: Meeting, policy: MeetingsPolicy) -> str:
    if meeting.sensitive:
        if policy.asr.sensitive_provider is None:
            raise SensitiveMeetingBlocked(
                "meeting is flagged sensitive and no provider is approved for sensitive audio"
            )
        return policy.asr.sensitive_provider
    return policy.asr.provider


def build_transcriber(name: str, settings: Settings, policy: MeetingsPolicy) -> Transcriber:
    if name == "elevenlabs_scribe":
        from meetings.asr.scribe import ScribeTranscriber

        return ScribeTranscriber(
            settings.scribe, model=policy.asr.model, no_retention=policy.asr.no_retention
        )
    raise ProviderNotAvailable(f"transcription provider {name!r} is not implemented yet")


def hints_for(meeting: Meeting, policy: MeetingsPolicy) -> TranscribeHints:
    language = meeting.language_hint
    secondary = [code for code in policy.languages if code != language] if language else []
    return TranscribeHints(
        language=language,
        secondary_languages=secondary,
        keyterms=list(policy.glossary) if policy.asr.keyterms == "glossary" else [],
        diarize=policy.asr.diarize,
    )
