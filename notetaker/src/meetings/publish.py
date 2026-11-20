"""Publish a finished meeting into fathom's Recordings folder.

fathom's Recordings page lists the sub-folders of one directory and reads each
folder's ``metadata.json``; Fireflies downloads already use that layout. A
notetaker meeting goes in as ``<YYYY-MM-DD>_<slug>_nt<uid12>/`` with:

* ``metadata.json`` (the Fireflies fields fathom reads, plus ``source``),
* the latest exports (``summary.txt`` and ``transcript.txt`` are what fathom
  attaches to the attendee email; docx/pdf/srt/… are there to download),
* ``audio.ogg``, the playback copy, when there is one.

The folder is built under a dot-name and renamed into place, so fathom never
lists a half-written meeting; re-publishing (new export version) replaces it.
"""

from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from meetings.exports.bundle import consent_line
from meetings.exports.service import latest_artifacts
from meetings.models import Capture, Meeting, Participant

_SLUG = re.compile(r"[^A-Za-z0-9]+")  # same rule as fathom's Fireflies download


def folder_suffix(meeting: Meeting) -> str:
    return f"_nt{meeting.uid[:12]}"


def folder_name(meeting: Meeting) -> str:
    when = meeting.actual_start or meeting.scheduled_start or meeting.created_at
    day = when.strftime("%Y-%m-%d") if when else "nodate"
    slug = _SLUG.sub("-", meeting.title or "").strip("-")[:60].strip("-") or "meeting"
    return f"{day}_{slug}{folder_suffix(meeting)}"


def _iso(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value else ""


def metadata(session: Session, meeting: Meeting) -> dict:
    people = session.scalars(
        select(Participant.display_name).where(
            Participant.meeting_id == meeting.id, Participant.is_bot.is_(False)
        )
    )
    return {
        "id": meeting.uid,
        "source": "notetaker",
        "title": meeting.title,
        "dateString": _iso(meeting.actual_start or meeting.scheduled_start),
        "duration": round((meeting.duration_ms or 0) / 60_000, 1),  # minutes, as Fireflies
        "platform": meeting.platform,
        "meeting_url": meeting.url or "",
        "organizer_email": meeting.organiser_email or "",
        "participants": list(meeting.attendee_emails or []),
        "speakers": sorted(set(people)),
        "language": meeting.primary_language or "",
        "consent": consent_line(meeting),
        "transcript_url": "",
    }


def publish_recording(session: Session, meeting: Meeting, root: Path) -> Path | None:
    """Write (or replace) the meeting's Recordings folder. None if nothing to publish."""
    artifacts = latest_artifacts(session, meeting.id)
    if not artifacts:
        return None
    root.mkdir(parents=True, exist_ok=True)
    final = root / folder_name(meeting)
    staging = root / f".{final.name}.tmp"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()

    for artifact in artifacts:
        shutil.copyfile(artifact.path, staging / artifact.name)
    capture = session.scalar(select(Capture).where(Capture.meeting_id == meeting.id))
    if capture is not None and capture.playback_path and Path(capture.playback_path).exists():
        shutil.copyfile(capture.playback_path, staging / "audio.ogg")
    (staging / "metadata.json").write_text(
        json.dumps(metadata(session, meeting), ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # Same meeting under an older name (title or date changed): replace it.
    for old in root.glob(f"*{folder_suffix(meeting)}"):
        if old.is_dir() and not old.name.startswith("."):
            shutil.rmtree(old)
    staging.rename(final)
    return final
