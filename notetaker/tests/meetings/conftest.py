"""Fixtures for the meetings service: in-memory SQLite and an explicit policy."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from meetings.config import ChunkingPolicy, DeliveryPolicy, MeetingsPolicy
from meetings.models import Base


@pytest.fixture
def mengine():
    engine = create_engine(
        "sqlite://",
        future=True,
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def msession(mengine) -> Session:
    factory = sessionmaker(bind=mengine, expire_on_commit=False, future=True)
    with factory() as session:
        yield session


@pytest.fixture
def mpolicy() -> MeetingsPolicy:
    """Explicit policy, so editing config/policy.yml never changes test outcomes."""
    return MeetingsPolicy(
        chunking=ChunkingPolicy(target_seconds=300, overlap_seconds=10),
        delivery=DeliveryPolicy(internal_domains=["lab.test"]),
        glossary=["CBC", "HbA1c", "Vitamin D"],
    )


class FakeNotesBackend:
    """Returns canned replies; records every request."""

    def __init__(self, notes: dict | None = None, verdicts: list[dict] | None = None, fail=None):
        self.notes = notes
        self.verdicts = verdicts or []
        self.fail = fail
        self.requests: list[dict] = []

    def complete(self, *, model, system, prompt, schema, max_tokens, effort):
        from meetings.notes.llm import LlmReply, NotesUnavailable

        self.requests.append({"model": model, "system": system, "prompt": prompt, "schema": schema})
        if self.fail and self.fail(model):
            raise NotesUnavailable("boom")
        if "verdicts" in schema["properties"]:
            return LlmReply({"verdicts": self.verdicts}, model, 100, 20)
        notes = self.notes or {
            "overview": "Short meeting.",
            "chapters": [],
            "decisions": [],
            "action_items": [],
            "open_questions": [],
        }
        import copy

        return LlmReply(copy.deepcopy(notes), model, 1000, 200)


@pytest.fixture
def notes_backend():
    return FakeNotesBackend()


class FakeMailer:
    from_address = "notetaker@lab.test"

    def __init__(self, fail: set[str] | None = None):
        self.sent = []
        self.fail = fail or set()

    def send(self, message):
        from meetings.delivery.mailer import SendFailed

        if message["To"] in self.fail:
            raise SendFailed("SMTPRecipientsRefused: 550")
        self.sent.append(message)


@pytest.fixture
def mailer():
    return FakeMailer()


SECRET = "s" * 40


@pytest.fixture
def msettings(tmp_path):
    from meetings.config import Settings

    return Settings(
        media_dir=tmp_path / "media", share_link_secret=SECRET, base_url="https://notes.lab.test"
    )


@pytest.fixture
def processed(msession, mpolicy, msettings):
    """A meeting with speakers, notes v1, exports v1 and a playback file."""
    from meetings.exports import docx_export, plain
    from meetings.exports.service import render_exports
    from meetings.media import MediaStore
    from meetings.models import Capture, Meeting, Notes, Participant, Segment, SpeakerTrack

    m = Meeting(
        platform="google_meet",
        title="Lab ops",
        primary_language="en",
        organiser_email="Sara@Lab.test",
        consent_method="admitted",
        consent_by="Dr. Sara",
        duration_ms=20_000,
    )
    msession.add(m)
    msession.flush()
    msession.add_all(
        [
            Participant(meeting_id=m.id, display_name="Ahmed", email="ahmed@lab.test"),
            Participant(meeting_id=m.id, display_name="Guest", email="guest@clinic.example"),
            Participant(meeting_id=m.id, display_name="Notetaker", is_bot=True),
        ]
    )
    ahmed = SpeakerTrack(meeting_id=m.id, label="P1", display_name="Ahmed", method="platform")
    unknown = SpeakerTrack(meeting_id=m.id, label="U1", display_name="Unknown speaker 1")
    msession.add_all([ahmed, unknown])
    msession.flush()
    s1 = Segment(
        meeting_id=m.id,
        start_ms=0,
        end_ms=4000,
        text_verbatim="CBC is ready",
        language="en",
        speaker_track_id=ahmed.id,
    )
    s2 = Segment(meeting_id=m.id, start_ms=5000, end_ms=9000, text_verbatim="زين، بنرسل الفاتورة",
                 language="ar", asr_confidence=0.4, speaker_track_id=unknown.id)  # fmt: skip
    msession.add_all([s1, s2])
    msession.flush()
    msession.add(
        Notes(
            meeting_id=m.id,
            version=1,
            language="en",
            content={
                "overview": "Results discussed.",
                "chapters": [],
                "decisions": [{"text": "Release CBC today", "segment_ids": [s1.id]}],
                "action_items": [
                    {
                        "task": "Send invoice",
                        "owner": "Unknown speaker 1",
                        "due": "",
                        "segment_ids": [s2.id],
                    }  # fmt: skip
                ],
                "open_questions": [],
                "talk_time": [{"speaker": "Unknown speaker 1", "seconds": 4, "percent": 50.0}],
                "grounding_checked": True,
            },
        )
    )
    media = MediaStore(msettings.media_dir)
    playback = media.meeting_dir(m.uid) / "playback.ogg"
    playback.write_bytes(b"OggS" + b"\0" * 2000)
    msession.add(
        Capture(
            meeting_id=m.id,
            source_path="x",
            audio_path="x",
            sha256="0" * 64,
            duration_ms=20_000,
            playback_path=str(playback),
        )
    )
    msession.flush()
    formats = {
        "summary.docx": ("summary", docx_export.summary_docx, True),
        "transcript.docx": ("transcript", docx_export.transcript_docx, False),
        "transcript.txt": ("transcript", plain.transcript_txt, False),
    }
    mpolicy.delivery.attachments = ["summary.docx", "transcript.docx"]
    render_exports(msession, m, mpolicy, media, formats=formats)
    msession.commit()
    return m


@pytest.fixture(autouse=True)
def _no_real_mail(monkeypatch):
    """Settings read .env; if it ever holds SMTP credentials, no test may use them."""
    import smtplib

    def refuse(*_args, **_kwargs):
        raise AssertionError("a test tried to open a real SMTP connection")

    monkeypatch.setattr(smtplib, "SMTP", refuse)
    monkeypatch.setattr(smtplib, "SMTP_SSL", refuse)
