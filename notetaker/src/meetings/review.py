"""Human review between processing and sending (spec §5.7, §6.3).

Every change produces a new notes version and a new export version, so what
was sent is always reconstructible, and a corrected version can be sent to
the same people again (deliveries are once per version).
"""

from __future__ import annotations

import copy

from sqlalchemy import select
from sqlalchemy.orm import Session

from meetings.config import MeetingsPolicy
from meetings.exports.service import ExportRun, render_exports
from meetings.media import MediaStore
from meetings.models import Meeting, Notes, SpeakerTrack
from meetings.notes.service import latest_notes, next_version
from meetings.speakers.service import rename_speaker

MAX_TEXT = 4000


def _new_notes_version(
    session: Session, meeting: Meeting, base: Notes, content: dict, *, human: bool
) -> Notes:
    notes = Notes(
        meeting_id=meeting.id,
        version=next_version(session, meeting.id),
        language=base.language,
        content=content,
        dropped_items=list(base.dropped_items or []),
        model=base.model,
        prompt_version=base.prompt_version,
        edited_by_human=human or base.edited_by_human,
    )
    session.add(notes)
    session.flush()
    return notes


def rename(
    session: Session,
    meeting: Meeting,
    label: str,
    new_name: str,
    *,
    policy: MeetingsPolicy,
    media: MediaStore,
) -> tuple[SpeakerTrack, ExportRun]:
    """Rename a speaker everywhere: transcript, notes owners, talk time, exports."""
    track = next((t for t in _tracks(session, meeting) if t.label == label), None)
    old_name = track.display_name if track else None
    track = rename_speaker(session, meeting, label, new_name)
    base = latest_notes(session, meeting.id)
    if base is not None and old_name and old_name != track.display_name:
        content = copy.deepcopy(base.content)
        for item in content.get("action_items", []):
            if item.get("owner") == old_name:
                item["owner"] = track.display_name
        for row in content.get("talk_time", []):
            if row.get("speaker") == old_name:
                row["speaker"] = track.display_name
        _new_notes_version(session, meeting, base, content, human=False)
    return track, render_exports(session, meeting, policy, media)


def _tracks(session: Session, meeting: Meeting) -> list[SpeakerTrack]:
    return list(session.scalars(select(SpeakerTrack).where(SpeakerTrack.meeting_id == meeting.id)))


def _clean(value) -> str:
    return " ".join(str(value or "").split())[:MAX_TEXT]


def _ids(value) -> list[int]:
    return [int(v) for v in value or [] if str(v).lstrip("-").isdigit()]


def edit_notes(
    session: Session,
    meeting: Meeting,
    edited: dict,
    *,
    policy: MeetingsPolicy,
    media: MediaStore,
) -> tuple[Notes, ExportRun]:
    """Replace the editable parts of the notes with a reviewer's version.

    Only overview, decisions, action items and open questions are editable;
    chapters and talk time are kept. Citations are kept per item; a new item
    has none, which is allowed for a human-written line.
    """
    base = latest_notes(session, meeting.id)
    if base is None:
        raise LookupError("this meeting has no notes to edit")
    content = copy.deepcopy(base.content)
    content["overview"] = _clean(edited.get("overview", content.get("overview")))
    content["decisions"] = [
        {"text": _clean(d.get("text")), "segment_ids": _ids(d.get("segment_ids"))}
        for d in edited.get("decisions", [])
        if _clean(d.get("text"))
    ]
    content["open_questions"] = [
        {"text": _clean(q.get("text")), "segment_ids": _ids(q.get("segment_ids"))}
        for q in edited.get("open_questions", [])
        if _clean(q.get("text"))
    ]
    content["action_items"] = [
        {
            "task": _clean(a.get("task")),
            "owner": _clean(a.get("owner"))[:300],
            "due": _clean(a.get("due"))[:100],
            "segment_ids": _ids(a.get("segment_ids")),
        }
        for a in edited.get("action_items", [])
        if _clean(a.get("task"))
    ]
    notes = _new_notes_version(session, meeting, base, content, human=True)
    return notes, render_exports(session, meeting, policy, media)
