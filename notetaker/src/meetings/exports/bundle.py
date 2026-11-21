"""Everything an export needs, read once from the database.

Renderers are pure functions of an :class:`ExportBundle`, so each format is
tested from a hand-built bundle without a database.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from meetings.models import Meeting, Notes, Participant, Segment

RTL_LANGUAGES = {"fa", "ar"}


@dataclass(slots=True)
class ExportSegment:
    id: int
    start_ms: int
    end_ms: int
    speaker: str
    language: str | None
    text: str
    is_gap: bool = False
    low_confidence: bool = False
    translations: dict = field(default_factory=dict)

    @property
    def rtl(self) -> bool:
        return self.language in RTL_LANGUAGES


@dataclass(slots=True)
class ExportBundle:
    uid: str
    title: str
    platform: str
    started_at: datetime | None
    duration_ms: int
    language: str | None
    attendees: list[str]
    consent_line: str
    segments: list[ExportSegment]
    notes: dict | None = None
    notes_language: str | None = None
    notes_version: int = 0


def clock(ms: int) -> str:
    seconds = ms // 1000
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def consent_line(meeting: Meeting) -> str:
    when = meeting.consent_at.strftime("%Y-%m-%d %H:%M UTC") if meeting.consent_at else "?"
    if meeting.consent_method == "upload":
        who = meeting.consent_by or "the organiser"
        return f"Recording uploaded by {who} on {when}."
    if meeting.consent_method == "admitted":
        host = meeting.consent_by or "the host"
        return f"Recorded with consent: notetaker admitted by {host} at {when}."
    if meeting.consent_method == "joined":
        return f"Recorded from {when}: the notetaker was in the meeting and announced it in chat."
    if meeting.consent_method == "chat_allow":
        who = meeting.consent_by or "a participant"
        return f"Recorded with consent: {who} replied 'allow' at {when}."
    return "Consent record missing."


def load_bundle(
    session: Session, meeting: Meeting, notes: Notes | None, threshold: float
) -> ExportBundle:
    segments = []
    for seg in session.scalars(
        select(Segment).where(Segment.meeting_id == meeting.id).order_by(Segment.start_ms)
    ):
        segments.append(
            ExportSegment(
                id=seg.id,
                start_ms=seg.start_ms,
                end_ms=seg.end_ms,
                speaker=seg.speaker.display_name if seg.speaker else "Unknown speaker",
                language=seg.language,
                text=seg.text_verbatim,
                is_gap=seg.is_gap,
                low_confidence=(
                    seg.language == "ar"
                    and seg.asr_confidence is not None
                    and seg.asr_confidence < threshold
                ),
                translations=dict(seg.translations or {}),
            )
        )
    attendees = [
        p.display_name
        for p in session.scalars(
            select(Participant).where(
                Participant.meeting_id == meeting.id, Participant.is_bot.is_(False)
            )
        )
    ]
    if not attendees:
        attendees = sorted({s.speaker for s in segments if not s.is_gap})
    return ExportBundle(
        uid=meeting.uid,
        title=meeting.title,
        platform=meeting.platform,
        started_at=meeting.actual_start or meeting.created_at,
        duration_ms=meeting.duration_ms or 0,
        language=meeting.primary_language,
        attendees=attendees,
        consent_line=consent_line(meeting),
        segments=segments,
        notes=dict(notes.content) if notes else None,
        notes_language=notes.language if notes else None,
        notes_version=notes.version if notes else 0,
    )
