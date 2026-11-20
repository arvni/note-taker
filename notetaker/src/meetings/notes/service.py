"""Notes stage: transcript rows → Claude → grounding → a versioned ``Notes`` row."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from meetings.config import MeetingsPolicy
from meetings.models import Meeting, Notes, Segment
from meetings.notes.generate import PROMPT_VERSION, Line, generate_notes, talk_time
from meetings.notes.grounding import ground
from meetings.notes.llm import NotesBackend, NotesUnavailable


def transcript_lines(session: Session, meeting: Meeting, policy: MeetingsPolicy) -> list[Line]:
    threshold = policy.arabic.review_threshold
    lines = []
    for seg in session.scalars(
        select(Segment).where(Segment.meeting_id == meeting.id).order_by(Segment.start_ms)
    ):
        if seg.is_gap or not seg.text_verbatim:
            continue
        low = (
            seg.language == "ar"
            and seg.asr_confidence is not None
            and seg.asr_confidence < threshold
        )
        speaker = seg.speaker.display_name if seg.speaker else "Unknown speaker"
        lines.append(Line(seg.id, seg.start_ms, speaker, seg.language, seg.text_verbatim, low))
    return lines


def summary_language(meeting: Meeting, policy: MeetingsPolicy) -> str:
    if policy.summary_language in ("en", "fa", "ar"):
        return policy.summary_language
    return meeting.primary_language or "en"


def next_version(session: Session, meeting_id: int) -> int:
    current = session.scalar(select(func.max(Notes.version)).where(Notes.meeting_id == meeting_id))
    return (current or 0) + 1


def latest_notes(session: Session, meeting_id: int) -> Notes | None:
    return session.scalar(
        select(Notes)
        .where(Notes.meeting_id == meeting_id, Notes.error.is_(None))
        .order_by(Notes.version.desc())
        .limit(1)
    )


def create_notes(
    session: Session, meeting: Meeting, policy: MeetingsPolicy, backend: NotesBackend
) -> Notes:
    lines = transcript_lines(session, meeting, policy)
    language = summary_language(meeting, policy)
    version = next_version(session, meeting.id)
    try:
        result = generate_notes(lines, backend, policy, language=language)
        content, dropped, g_in, g_out, checked = ground(
            result.content, lines, backend, model=policy.llm.grounding_model
        )
    except NotesUnavailable as exc:
        # Fail closed: the error is the record, not an empty set of notes.
        session.add(
            Notes(
                meeting_id=meeting.id,
                version=version,
                language=language,
                model=policy.llm.model,
                prompt_version=PROMPT_VERSION,
                error=str(exc),
            )
        )
        session.commit()
        raise

    durations = {
        seg.id: seg.end_ms - seg.start_ms
        for seg in session.scalars(select(Segment).where(Segment.meeting_id == meeting.id))
    }
    content["talk_time"] = talk_time(lines, durations)
    content["grounding_checked"] = checked
    budget = policy.budget
    tokens_in = result.input_tokens + g_in
    tokens_out = result.output_tokens + g_out
    meeting.cost_usd += (
        tokens_in * budget.llm_usd_per_mtok_in + tokens_out * budget.llm_usd_per_mtok_out
    ) / 1_000_000
    notes = Notes(
        meeting_id=meeting.id,
        version=version,
        language=language,
        content=content,
        dropped_items=result.dropped + dropped,
        model=result.model,
        prompt_version=PROMPT_VERSION,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
    )
    session.add(notes)
    session.flush()
    return notes
