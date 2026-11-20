"""Send a meeting's notes, at most once per (meeting, recipient, version, kind).

Each send is *claimed* first: a ``Delivery`` row in state ``sending`` is
committed before the mail server is contacted, so a double click, a retry or a
second worker finds the claim and does nothing. A failure is recorded on the
row and may be retried; a ``sent`` row is final. A row stuck in ``sending``
(process died mid-send) is left for a human: re-sending it automatically could
email someone twice.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from common.timeutil import utcnow
from meetings.config import MeetingsPolicy, Settings
from meetings.delivery.compose import (
    compose_notes_email,
    compose_outcome_notice,
    compose_review_notice,
)
from meetings.delivery.mailer import Mailer, SendFailed
from meetings.delivery.recipients import check_recipients, is_internal, normalise_email
from meetings.exports.bundle import load_bundle
from meetings.exports.service import latest_artifacts
from meetings.models import Delivery, Meeting, Participant
from meetings.notes.service import latest_notes
from meetings.sharing import ShareLinksDisabled, share_url

logger = logging.getLogger(__name__)


class NothingToSend(RuntimeError):
    pass


@dataclass(slots=True)
class DeliveryReport:
    version: int
    sent: list[str] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)


def default_recipients(session: Session, meeting: Meeting) -> list[str]:
    emails = [
        p.email
        for p in session.scalars(
            select(Participant).where(
                Participant.meeting_id == meeting.id, Participant.is_bot.is_(False)
            )
        )
        if p.email
    ]
    if meeting.organiser_email:
        emails.insert(0, meeting.organiser_email)
    seen: dict[str, None] = {}
    for e in emails:
        if (n := normalise_email(e)) is not None:
            seen.setdefault(n, None)
    return list(seen)


def _claim(session: Session, meeting: Meeting, recipient: str, version: int, kind: str):
    """Return a Delivery row now owned by this call, or None if already handled."""
    row = session.scalar(
        select(Delivery).where(
            Delivery.meeting_id == meeting.id,
            Delivery.recipient == recipient,
            Delivery.artifact_version == version,
            Delivery.kind == kind,
        )
    )
    if row is None:
        row = Delivery(
            meeting_id=meeting.id,
            recipient=recipient,
            artifact_version=version,
            kind=kind,
            status="sending",
            attempts=1,
        )
        session.add(row)
        try:
            session.commit()
        except IntegrityError:  # another request claimed it first
            session.rollback()
            return None
        return row
    if row.status in ("sent", "sending"):
        return None
    row.status, row.attempts, row.error = "sending", row.attempts + 1, None
    session.commit()
    return row


def _finish(session: Session, row: Delivery, error: str | None, approved_by: str | None):
    row.approved_by = approved_by
    if error is None:
        row.status, row.sent_at = "sent", utcnow()
    else:
        row.status, row.error = "failed", error[:2000]
    session.commit()


def send_notes(
    session: Session,
    meeting: Meeting,
    recipients: list[str],
    *,
    approved_by: str | None,
    approved_external: bool,
    mailer: Mailer,
    settings: Settings,
    policy: MeetingsPolicy,
) -> DeliveryReport:
    artifacts = latest_artifacts(session, meeting.id)
    notes = latest_notes(session, meeting.id)
    if not artifacts or notes is None:
        raise NothingToSend("no notes/exports yet; process the meeting first")
    version = artifacts[0].version
    report = DeliveryReport(version=version)

    by_name = {a.name: Path(a.path) for a in artifacts}
    files, omitted, total = [], [], 0
    limit = policy.delivery.max_attachment_mb * 1024 * 1024
    for name in policy.delivery.attachments:
        path = by_name.get(name)
        if path is None or not path.exists():
            continue
        size = path.stat().st_size
        if total + size > limit:
            omitted.append(name)
            continue
        files.append(path)
        total += size

    try:
        link = share_url(
            settings.base_url,
            meeting.uid,
            settings.share_link_secret,
            policy.delivery.share_link_ttl_days,
        )
    except ShareLinksDisabled:
        link = None
    bundle = load_bundle(session, meeting, notes, policy.arabic.review_threshold)

    for check in check_recipients(recipients, policy.delivery, approved_external=approved_external):
        if not check.allowed:
            report.refused[check.email] = check.reason
            continue
        row = _claim(session, meeting, check.email, version, "notes")
        if row is None:
            report.already.append(check.email)
            continue
        message = compose_notes_email(
            bundle,
            sender=mailer.from_address,
            recipient=check.email,
            share_url=link,
            attachments=files,
            omitted=omitted,
        )
        try:
            mailer.send(message)
        except SendFailed as exc:
            logger.warning("delivery to %s failed: %s", check.email, exc)
            _finish(session, row, str(exc), approved_by)
            report.failed[check.email] = str(exc)
            continue
        _finish(session, row, None, approved_by)
        report.sent.append(check.email)

    if report.sent:
        meeting.status = "delivered"
        session.commit()
    return report


def send_review_notice(
    session: Session,
    meeting: Meeting,
    *,
    mailer: Mailer,
    settings: Settings,
    policy: MeetingsPolicy,
) -> bool:
    """Tell the (internal) organiser the notes are ready. True if sent now."""
    organiser = normalise_email(meeting.organiser_email or "")
    if organiser is None or not is_internal(organiser, policy.delivery.internal_domains):
        return False
    artifacts = latest_artifacts(session, meeting.id)
    if not artifacts:
        return False
    row = _claim(session, meeting, organiser, artifacts[0].version, "review_notice")
    if row is None:
        return False
    message = compose_review_notice(
        meeting.title,
        sender=mailer.from_address,
        recipient=organiser,
        review_url=f"{settings.base_url.rstrip('/')}/meetings/{meeting.uid}",
    )
    try:
        mailer.send(message)
    except SendFailed as exc:
        _finish(session, row, str(exc), None)
        return False
    _finish(session, row, None, None)
    return True


def auto_deliver(
    session: Session,
    meeting: Meeting,
    *,
    mailer: Mailer,
    settings: Settings,
    policy: MeetingsPolicy,
) -> DeliveryReport | bool:
    """The pipeline's ``deliver`` stage, per ``delivery.mode``.

    ``review_first``: only the review notice to the organiser.
    ``auto_internal_only``: notes to internal recipients.
    ``auto_all``: also external ones, when ``allow_external_recipients`` is on —
    in this mode that policy switch is the organisation's standing approval.
    """
    mode = policy.delivery.mode
    if mode == "review_first":
        return send_review_notice(session, meeting, mailer=mailer, settings=settings, policy=policy)
    return send_notes(
        session,
        meeting,
        default_recipients(session, meeting),
        approved_by=f"policy:{mode}",
        approved_external=mode == "auto_all",
        mailer=mailer,
        settings=settings,
        policy=policy,
    )


def send_outcome_notice(
    session: Session,
    meeting: Meeting,
    *,
    mailer: Mailer,
    policy: MeetingsPolicy,
) -> bool:
    """Tell an internal organiser the bot recorded nothing, and why (spec §3.4.1)."""
    organiser = normalise_email(meeting.organiser_email or "")
    if organiser is None or not is_internal(organiser, policy.delivery.internal_domains):
        return False
    row = _claim(session, meeting, organiser, 0, "outcome")
    if row is None:
        return False
    message = compose_outcome_notice(
        meeting.title,
        meeting.status,
        meeting.status_detail or "",
        sender=mailer.from_address,
        recipient=organiser,
    )
    try:
        mailer.send(message)
    except SendFailed as exc:
        _finish(session, row, str(exc), None)
        return False
    _finish(session, row, None, None)
    return True
