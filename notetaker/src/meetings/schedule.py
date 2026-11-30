"""The meetings fathom wants recorded, kept in step with its synced calendar.

fathom's worker sends the full list of upcoming meetings (within a horizon)
every minute. ``reconcile`` makes the scheduled rows match that list:

* new key → a ``scheduled`` meeting;
* known key, still ``scheduled`` → title/time/link/attendees updated;
* ``scheduled`` meeting inside the horizon whose key is no longer sent →
  ``cancelled`` (removed or cancelled in the calendar).

Meetings the bot has already started (any status past ``scheduled``) are never
touched, so a late calendar edit cannot disturb a call in progress. Only links
a bot adapter can join are accepted; the rest are reported as skipped.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from common.timeutil import to_utc
from meetings.asr.providers import is_sensitive
from meetings.bot.adapters import adapter_for
from meetings.config import MeetingsPolicy
from meetings.models import Meeting


class ScheduledItem(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    url: str
    title: str = ""
    starts_at: datetime
    ends_at: datetime | None = None
    organiser_email: str | None = None
    attendees: list[str] = Field(default_factory=list)

    @field_validator("attendees", mode="before")
    @classmethod
    def _null_is_empty(cls, value):
        return [] if value is None else value


class ScheduleRequest(BaseModel):
    meetings: list[ScheduledItem]
    # The window fathom's list covers. Scheduled meetings beyond it are left
    # alone (the list simply doesn't reach them yet).
    horizon_hours: float = Field(default=24, gt=0, le=24 * 14)


@dataclass
class ReconcileReport:
    added: int = 0
    updated: int = 0
    cancelled: int = 0
    unchanged: int = 0
    skipped: dict[str, str] = field(default_factory=dict)  # key → reason


def _platform(url: str) -> str | None:
    try:
        return adapter_for(url).platform
    except ValueError:
        return None


def reconcile(
    session: Session, request: ScheduleRequest, policy: MeetingsPolicy, *, now: datetime
) -> ReconcileReport:
    report = ReconcileReport()
    horizon_end = now + timedelta(hours=request.horizon_hours)
    sent: set[str] = set()

    for item in request.meetings:
        platform = _platform(item.url)
        if platform is None:
            report.skipped[item.key] = "no bot for this meeting link yet"
            continue
        if platform not in policy.platforms:
            report.skipped[item.key] = f"{platform} is turned off in policy"
            continue
        sent.add(item.key)
        start = to_utc(item.starts_at)
        end = to_utc(item.ends_at) if item.ends_at else None
        attendees = sorted({a.strip().lower() for a in item.attendees if a.strip()})
        values = {
            "url": item.url,
            "title": item.title or "Meeting",
            "scheduled_start": start,
            "scheduled_end": end,
            "organiser_email": item.organiser_email,
            "attendee_emails": attendees,
        }
        meeting = session.scalar(select(Meeting).where(Meeting.external_key == item.key))
        if meeting is None:
            meeting = Meeting(
                platform=platform, external_key=item.key, status="scheduled", **values
            )
            meeting.sensitive = is_sensitive(meeting.title, policy.asr.sensitive_keywords)
            session.add(meeting)
            report.added += 1
            continue
        if meeting.status not in ("scheduled", "cancelled"):
            report.unchanged += 1  # the bot already has it
            continue
        changed = meeting.status == "cancelled" or any(
            getattr(meeting, k) != v for k, v in values.items()
        )
        if changed:
            for k, v in values.items():
                setattr(meeting, k, v)
            meeting.platform, meeting.status = platform, "scheduled"
            meeting.sensitive = is_sensitive(meeting.title, policy.asr.sensitive_keywords)
            report.updated += 1
        else:
            report.unchanged += 1

    stale = session.scalars(
        select(Meeting).where(
            Meeting.status == "scheduled",
            Meeting.external_key.is_not(None),
            Meeting.scheduled_start <= horizon_end,
        )
    )
    for meeting in stale:
        if meeting.external_key not in sent and _end(meeting, policy) > now:
            meeting.status = "cancelled"
            meeting.status_detail = "no longer in the calendar"
            report.cancelled += 1
    session.commit()
    return report


def _end(meeting: Meeting, policy: MeetingsPolicy) -> datetime:
    if meeting.scheduled_end is not None:
        return meeting.scheduled_end
    return meeting.scheduled_start + timedelta(minutes=policy.bot.assumed_length_minutes)


def due(session: Session, policy: MeetingsPolicy, *, now: datetime) -> list[Meeting]:
    """Scheduled meetings the bot should join now, earliest first."""
    lead = timedelta(minutes=policy.bot.join_lead_minutes)
    candidates = session.scalars(
        select(Meeting)
        .where(Meeting.status == "scheduled", Meeting.scheduled_start <= now + lead)
        .order_by(Meeting.scheduled_start)
    )
    return [m for m in candidates if _end(m, policy) > now]


def expire(session: Session, policy: MeetingsPolicy, *, now: datetime) -> int:
    """Mark scheduled meetings that ended without a bot (pool full, downtime)."""
    count = 0
    for meeting in session.scalars(select(Meeting).where(Meeting.status == "scheduled")):
        if meeting.scheduled_start is not None and _end(meeting, policy) <= now:
            meeting.status = "missed"
            meeting.status_detail = "ended before a bot was free to join"
            count += 1
    session.commit()
    return count
