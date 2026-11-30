"""Share links, recipients and the single send path (M5/M6)."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from meetings.config import DeliveryPolicy
from meetings.delivery.mailer import MailerUnavailable, SmtpMailer
from meetings.delivery.recipients import check_recipients
from meetings.delivery.service import (
    NothingToSend,
    auto_deliver,
    default_recipients,
    send_notes,
    send_review_notice,
)
from meetings.models import Delivery, Meeting
from meetings.sharing import (
    ShareLinkInvalid,
    ShareLinksDisabled,
    make_token,
    share_url,
    verify_token,
)
from tests.meetings.conftest import SECRET, FakeMailer

UID = "0123456789abcdef0123456789abcdef"


# ------------------------------------------------------------------ sharing
def test_token_round_trip_and_expiry():
    token = make_token(UID, SECRET, 30, now=1_000_000)
    assert verify_token(token, SECRET, now=1_000_000 + 29 * 86_400) == UID
    with pytest.raises(ShareLinkInvalid, match="expired"):
        verify_token(token, SECRET, now=1_000_000 + 31 * 86_400)


@pytest.mark.parametrize(
    "tamper",
    [
        lambda t: "f" + t[1:],  # other meeting
        lambda t: t.replace(t.split(".")[1], str(int(t.split(".")[1]) + 86_400 * 365)),  # expiry
        lambda t: t[:-2] + ("AA" if not t.endswith("AA") else "BB"),  # signature
        lambda t: t + ".x",
        lambda t: "../etc." + t,
    ],
)
def test_tampered_tokens_are_rejected(tamper):
    token = make_token(UID, SECRET, 30, now=1_000_000)
    with pytest.raises(ShareLinkInvalid):
        verify_token(tamper(token), SECRET, now=1_000_000)


def test_other_secret_rejects_and_short_secret_disables():
    token = make_token(UID, SECRET, 30)
    with pytest.raises(ShareLinkInvalid):
        verify_token(token, "t" * 40)
    with pytest.raises(ShareLinksDisabled):
        make_token(UID, "short", 30)
    with pytest.raises(ShareLinkInvalid, match="disabled"):
        verify_token(token, "")
    assert share_url("https://x.test/", UID, SECRET, 1).startswith("https://x.test/share/" + UID)


# --------------------------------------------------------------- recipients
def test_recipient_rules():
    policy = DeliveryPolicy(internal_domains=["lab.test"])
    checks = check_recipients(
        ["A@Lab.test", "a@lab.test", "b@eu.lab.test", "x@evil-lab.test",
         "c@clinic.example", "nope"],
        policy,
        approved_external=True,
    )  # fmt: skip
    by = {c.email: c for c in checks}
    assert len(checks) == 5  # duplicate (case) removed
    assert by["a@lab.test"].allowed and by["b@eu.lab.test"].allowed
    assert not by["x@evil-lab.test"].allowed  # suffix without a dot is not a subdomain
    assert by["c@clinic.example"].reason == "external recipients are off in policy"
    assert by["nope"].reason == "not a valid email address"

    policy.allow_external_recipients = True
    assert check_recipients(["c@clinic.example"], policy, approved_external=True)[0].allowed
    unapproved = check_recipients(["c@clinic.example"], policy, approved_external=False)[0]
    assert unapproved.reason == "external recipient not approved"


def test_default_recipients_skip_bots_and_normalise(msession, processed):
    assert default_recipients(msession, processed) == [
        "sara@lab.test",
        "ahmed@lab.test",
        "guest@clinic.example",
    ]


# ------------------------------------------------------------------- send
def _send(msession, meeting, mpolicy, msettings, mailer, to, **kw):
    return send_notes(
        msession,
        meeting,
        to,
        approved_by=kw.get("approved_by", "sara@lab.test"),
        approved_external=kw.get("approved_external", False),
        mailer=mailer,
        settings=msettings,
        policy=mpolicy,
    )


def test_send_once_per_recipient_and_version(msession, mpolicy, msettings, processed, mailer):
    report = _send(msession, processed, mpolicy, msettings, mailer, ["ahmed@lab.test"])
    assert report.sent == ["ahmed@lab.test"] and report.version == 1
    again = _send(msession, processed, mpolicy, msettings, mailer, ["AHMED@lab.test"])
    assert again.sent == [] and again.already == ["ahmed@lab.test"]
    assert len(mailer.sent) == 1
    row = msession.scalar(select(Delivery))
    assert (row.status, row.approved_by, row.kind) == ("sent", "sara@lab.test", "notes")
    assert processed.status == "delivered"


def test_email_content_link_and_attachments(msession, mpolicy, msettings, processed, mailer):
    _send(msession, processed, mpolicy, msettings, mailer, ["ahmed@lab.test"])
    message = mailer.sent[0]
    assert message["Subject"].startswith("Meeting notes: Lab ops")
    assert message["From"] == "Meeting notetaker <notetaker@lab.test>"
    text = message.get_body(("plain",)).get_content()
    assert "Release CBC today [00:00:00]" in text
    assert "Send invoice — Owner: Unknown speaker 1 [00:00:05]" in text
    assert f"https://notes.lab.test/share/{processed.uid}." in text
    assert "notetaker admitted by Dr. Sara" in text
    names = [p.get_filename() for p in message.iter_attachments()]
    assert names == ["summary.docx", "transcript.docx"]


def test_oversized_attachments_are_linked_instead(msession, mpolicy, msettings, processed, mailer):
    mpolicy.delivery.max_attachment_mb = 0
    _send(msession, processed, mpolicy, msettings, mailer, ["ahmed@lab.test"])
    message = mailer.sent[0]
    assert list(message.iter_attachments()) == []
    assert "Too large to attach (use the link): summary.docx, transcript.docx" in (
        message.get_body(("plain",)).get_content()
    )


def test_external_refused_by_default(msession, mpolicy, msettings, processed, mailer):
    report = _send(
        msession, processed, mpolicy, msettings, mailer, ["guest@clinic.example"],
        approved_external=True,
    )  # fmt: skip
    assert report.refused == {"guest@clinic.example": "external recipients are off in policy"}
    assert mailer.sent == [] and msession.scalar(select(Delivery)) is None


def test_failure_is_recorded_and_retryable(msession, mpolicy, msettings, processed):
    flaky = FakeMailer(fail={"ahmed@lab.test"})
    report = _send(msession, processed, mpolicy, msettings, flaky, ["ahmed@lab.test"])
    assert "550" in report.failed["ahmed@lab.test"]
    row = msession.scalar(select(Delivery))
    assert row.status == "failed" and "550" in row.error
    flaky.fail.clear()
    retry = _send(msession, processed, mpolicy, msettings, flaky, ["ahmed@lab.test"])
    assert retry.sent == ["ahmed@lab.test"]
    assert (row.status, row.attempts, row.error) == ("sent", 2, None)


def test_stuck_sending_row_is_not_resent(msession, mpolicy, msettings, processed, mailer):
    msession.add(
        Delivery(
            meeting_id=processed.id,
            recipient="ahmed@lab.test",
            artifact_version=1,
            kind="notes",
            status="sending",
        )  # fmt: skip
    )
    msession.commit()
    report = _send(msession, processed, mpolicy, msettings, mailer, ["ahmed@lab.test"])
    assert report.already == ["ahmed@lab.test"] and mailer.sent == []


def test_nothing_to_send_before_processing(msession, mpolicy, msettings, mailer):
    meeting = Meeting(platform="upload", title="empty")
    msession.add(meeting)
    msession.flush()
    with pytest.raises(NothingToSend):
        _send(msession, meeting, mpolicy, msettings, mailer, ["a@lab.test"])


def test_review_notice_once_and_internal_only(msession, mpolicy, msettings, processed, mailer):
    assert send_review_notice(
        msession, processed, mailer=mailer, settings=msettings, policy=mpolicy
    )
    assert not send_review_notice(
        msession, processed, mailer=mailer, settings=msettings, policy=mpolicy
    )
    assert mailer.sent[0]["To"] == "sara@lab.test"
    body = mailer.sent[0].get_content()
    assert f"https://notes.lab.test/meetings/{processed.uid}" in body
    processed.organiser_email = "boss@clinic.example"
    assert not send_review_notice(
        msession, processed, mailer=mailer, settings=msettings, policy=mpolicy
    )


def test_auto_modes(msession, mpolicy, msettings, processed, mailer):
    assert auto_deliver(msession, processed, mailer=mailer, settings=msettings, policy=mpolicy)
    assert [m["Subject"].split(":")[0] for m in mailer.sent] == ["Notes ready for review"]

    mpolicy.delivery.mode = "auto_internal_only"
    report = auto_deliver(msession, processed, mailer=mailer, settings=msettings, policy=mpolicy)
    assert sorted(report.sent) == ["ahmed@lab.test", "sara@lab.test"]
    assert "guest@clinic.example" in report.refused

    mpolicy.delivery.mode = "auto_all"
    mpolicy.delivery.allow_external_recipients = True
    report = auto_deliver(msession, processed, mailer=mailer, settings=msettings, policy=mpolicy)
    assert report.sent == ["guest@clinic.example"]
    assert sorted(report.already) == ["ahmed@lab.test", "sara@lab.test"]


def test_smtp_mailer_needs_configuration():
    from meetings.config import SmtpSettings

    with pytest.raises(MailerUnavailable):
        SmtpMailer(SmtpSettings())
