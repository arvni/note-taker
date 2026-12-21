"""Attend one meeting end to end: join → (consent) → capture → store → pipeline.

What is stored depends on consent (spec §3.4.1, §8):

* recorded with consent (``captured``, or ``interrupted`` with audio, or a
  stop under ``keep_until_stop``): audio, roster, speaker timeline, consent
  record, then the normal pipeline;
* not recorded (``not_admitted``, ``consent_declined``, a discarded stop, or a
  failure before recording): only the outcome and its reason. No audio, no
  roster, no timeline. The internal organiser gets a short note.
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Callable
from pathlib import Path

from sqlalchemy.orm import Session

from common.timeutil import utcnow
from meetings.asr.providers import is_sensitive
from meetings.bot.adapters import adapter_for
from meetings.bot.capture import AudioCapture, PulseCapture
from meetings.bot.runner import BotResult, run_bot
from meetings.bot.streams import StreamRecorder
from meetings.config import MeetingsPolicy, Settings
from meetings.delivery.mailer import Mailer, MailerUnavailable, build_mailer
from meetings.delivery.service import send_outcome_notice
from meetings.media import MediaStore, sha256_file
from meetings.models import Capture, Meeting, Participant, SpeakerTimelineEntry

logger = logging.getLogger(__name__)


def create_meeting(
    session: Session,
    url: str,
    policy: MeetingsPolicy,
    *,
    title: str = "",
    organiser_email: str | None = None,
) -> Meeting:
    adapter = adapter_for(url)
    meeting = Meeting(
        platform=adapter.platform,
        url=url,
        title=title or "Meeting",
        organiser_email=organiser_email,
        status="joining",
    )
    meeting.sensitive = is_sensitive(meeting.title, policy.asr.sensitive_keywords)
    session.add(meeting)
    session.commit()
    return meeting


def store_result(
    session: Session,
    meeting: Meeting,
    result: BotResult,
    *,
    media: MediaStore,
    policy: MeetingsPolicy,
) -> bool:
    """Persist what consent allows. Returns True when there is audio to process."""
    meeting.actual_start, meeting.actual_end = result.started_at, result.ended_at
    meeting.status_detail = result.reason or None
    meeting.stopped_by = result.stopped_by
    if result.stopped_by:
        meeting.stopped_at = result.ended_at

    kept = result.audio_path is not None and result.audio_path.exists()
    if not kept:
        meeting.status = result.outcome if result.outcome != "captured" else "failed"
        bot_dir = media.meeting_dir(meeting.uid) / "bot"
        shutil.rmtree(bot_dir, ignore_errors=True)  # no audio, no roster, no timeline
        session.commit()
        return False

    meeting.consent_method = result.consent_method
    meeting.consent_by = result.consent_by
    meeting.consent_at = result.consent_at
    meeting.consent_notice_sent_at = result.consent_at if result.notices else None
    meeting.duration_ms = result.duration_ms

    folder = media.meeting_dir(meeting.uid)
    source = folder / f"source{result.audio_path.suffix}"
    shutil.move(str(result.audio_path), source)
    sidecar = json.dumps(result.sidecar(), ensure_ascii=False)

    session.add(
        Participant(meeting_id=meeting.id, display_name=policy.bot_display_name, is_bot=True)
    )
    participants: dict[str, Participant] = {}
    for row in result.roster:
        p = Participant(
            meeting_id=meeting.id,
            display_name=row["name"],
            platform_key=row["name"],
            joined_ms=row["joined_ms"],
            left_ms=row["left_ms"],
        )
        session.add(p)
        participants[row["name"]] = p
    session.flush()
    for span in result.spans:
        p = participants.get(span["name"])
        if p is None:  # spoke but never in the roster sample: add them
            p = participants[span["name"]] = Participant(
                meeting_id=meeting.id, display_name=span["name"], platform_key=span["name"]
            )
            session.add(p)
            session.flush()
        session.add(
            SpeakerTimelineEntry(
                meeting_id=meeting.id,
                participant_id=p.id,
                start_ms=span["start_ms"],
                end_ms=span["end_ms"],
            )
        )
    session.add(
        Capture(
            meeting_id=meeting.id,
            source_path=str(source),
            audio_path="",
            sha256=sha256_file(source),
            duration_ms=result.duration_ms,
            sidecar=json.loads(sidecar),
        )
    )
    meeting.status = "captured"
    if result.outcome == "interrupted":
        meeting.status_detail = f"recording interrupted: {result.reason}"
    session.commit()
    return True


async def attend(
    session: Session,
    meeting: Meeting,
    *,
    settings: Settings,
    policy: MeetingsPolicy,
    launch=None,
    capture: AudioCapture | None = None,
    mailer_factory: Callable[[], Mailer] | None = None,
    process: Callable[[Meeting], object] | None = None,
) -> BotResult:
    from meetings.bot.browser import launch_page

    media = MediaStore(settings.media_dir)
    adapter = adapter_for(meeting.url)
    account = policy.accounts.get(adapter.platform, "default")
    launch = launch or (lambda: launch_page(settings, account))
    capture = capture or PulseCapture(f"{settings.pulse_sink}.monitor")
    out_dir: Path = media.meeting_dir(meeting.uid) / "bot"

    # Leave a standing room in good time: cap recording at the meeting's own
    # length (from the calendar, else assumed_length) plus the overrun grace,
    # never beyond the hard max_meeting_minutes.
    expected_minutes = policy.bot.assumed_length_minutes
    if meeting.scheduled_start is not None and meeting.scheduled_end is not None:
        delta = (meeting.scheduled_end - meeting.scheduled_start).total_seconds() / 60
        if delta > 0:
            expected_minutes = delta
    max_minutes = min(
        policy.limits.max_meeting_minutes,
        expected_minutes + policy.limits.overrun_grace_minutes,
    )

    def mark(status: str) -> None:
        """Persist a live status change from the bot (web UI shows it at once)."""
        meeting.status = status
        if status == "recording" and meeting.actual_start is None:
            meeting.actual_start = utcnow()
        session.commit()

    async with launch() as page:
        streams = StreamRecorder(out_dir) if policy.bot.record_streams else None
        result = await run_bot(
            page,
            adapter,
            capture,
            policy,
            url=meeting.url,
            out_dir=out_dir,
            streams=streams,
            max_minutes=max_minutes,
            on_state=mark,
        )
    if store_result(session, meeting, result, media=media, policy=policy):
        if process is not None:
            process(meeting)
    else:
        try:
            mailer = (mailer_factory or (lambda: build_mailer(settings.smtp)))()
        except MailerUnavailable:
            logger.info("no mailbox configured; organiser not told about %s", meeting.status)
        else:
            send_outcome_notice(session, meeting, mailer=mailer, policy=policy)
    return result
