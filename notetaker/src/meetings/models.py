"""Tables for the meetings service (spec §7), all prefixed ``meetings_``.

The prefix keeps them apart from fathom's own tables (owned by its Go
migrations) when both live in the same Postgres database.

Timestamps are naive UTC (see :mod:`common.timeutil`). Positions inside a
meeting are integer milliseconds on the **meeting clock** — zero is the first
sample of the recording — so audio, transcript and speaker timeline line up
without any timezone arithmetic.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from common.timeutil import utcnow

# --- vocabularies ----------------------------------------------------------
MEETING_STATUSES = (
    "scheduled",
    "joining",
    "waiting_in_lobby",
    "awaiting_consent",
    "recording",
    "captured",
    "processing",
    "ready",
    "delivered",
    # end states where nothing (or nothing usable) was recorded
    "not_admitted",
    "consent_declined",
    "stopped_by_attendee",
    "busy",
    "failed",
)
CONSENT_METHODS = ("admitted", "joined", "chat_allow", "upload")
SPEAKER_METHODS = ("platform", "device", "reference_clip", "overlap_link", "manual", "none")
CHUNK_STATUSES = ("pending", "done", "failed")
STAGE_STATUSES = ("pending", "running", "done", "failed")
DELIVERY_STATUSES = ("pending", "sent", "failed", "refused")


def _uid() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSON, list: JSON}


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class Meeting(TimestampMixin, Base):
    __tablename__ = "meetings_meetings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Public, unguessable id used in URLs and share links — never the integer.
    uid: Mapped[str] = mapped_column(String(32), unique=True, default=_uid, nullable=False)
    platform: Mapped[str] = mapped_column(String(20), nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    organiser_email: Mapped[str | None] = mapped_column(String(320))
    # Set when fathom scheduled this meeting from the synced calendar: the key it
    # uses for the occurrence, so re-sending the schedule is idempotent.
    external_key: Mapped[str | None] = mapped_column(String(80), unique=True)
    attendee_emails: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    scheduled_start: Mapped[datetime | None] = mapped_column(DateTime)
    scheduled_end: Mapped[datetime | None] = mapped_column(DateTime)
    # fathom Recordings folder this meeting was published to, and whether fathom
    # has been told (it then emails the attendees).
    published_dir: Mapped[str | None] = mapped_column(String(200))
    published_at: Mapped[datetime | None] = mapped_column(DateTime)  # first publish
    notified_at: Mapped[datetime | None] = mapped_column(DateTime)
    notify_attempted_at: Mapped[datetime | None] = mapped_column(DateTime)
    notify_error: Mapped[str | None] = mapped_column(Text)
    actual_start: Mapped[datetime | None] = mapped_column(DateTime)
    actual_end: Mapped[datetime | None] = mapped_column(DateTime)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24), default="scheduled", nullable=False)
    status_detail: Mapped[str | None] = mapped_column(Text)
    primary_language: Mapped[str | None] = mapped_column(String(8))
    language_hint: Mapped[str | None] = mapped_column(String(8))
    sensitive: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    consent_notice_sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    consent_method: Mapped[str | None] = mapped_column(String(16))
    consent_by: Mapped[str | None] = mapped_column(String(300))
    consent_at: Mapped[datetime | None] = mapped_column(DateTime)
    stopped_by: Mapped[str | None] = mapped_column(String(300))
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime)

    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    participants: Mapped[list[Participant]] = relationship(
        back_populates="meeting", cascade="all, delete-orphan"
    )
    segments: Mapped[list[Segment]] = relationship(
        back_populates="meeting", cascade="all, delete-orphan", order_by="Segment.start_ms"
    )


class Participant(Base):
    __tablename__ = "meetings_participants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    display_name: Mapped[str] = mapped_column(String(300), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320))
    # Stable per-meeting key from the platform's roster, when it exposes one.
    platform_key: Mapped[str | None] = mapped_column(String(300))
    joined_ms: Mapped[int | None] = mapped_column(Integer)
    left_ms: Mapped[int | None] = mapped_column(Integer)
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_external: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    meeting: Mapped[Meeting] = relationship(back_populates="participants")


class Capture(TimestampMixin, Base):
    __tablename__ = "meetings_captures"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_meetings.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    source_path: Mapped[str | None] = mapped_column(Text)
    audio_path: Mapped[str] = mapped_column(Text, nullable=False)  # 16 kHz mono FLAC, for ASR
    playback_path: Mapped[str | None] = mapped_column(Text)  # Opus, for attendees
    video_path: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    sidecar: Mapped[dict] = mapped_column(default=dict)


class Chunk(TimestampMixin, Base):
    __tablename__ = "meetings_chunks"
    __table_args__ = (UniqueConstraint("meeting_id", "seq", "provider", name="uq_chunk_once"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    path: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str | None] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(12), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    # The provider's response, kept so stitching can be re-run without re-billing.
    result: Mapped[dict | None] = mapped_column(JSON)


class SpeakerTimelineEntry(Base):
    """Who the platform highlighted as speaking, on the meeting clock (§5.2)."""

    __tablename__ = "meetings_speaker_timeline"
    __table_args__ = (Index("ix_timeline_meeting_start", "meeting_id", "start_ms"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_meetings.id", ondelete="CASCADE"), nullable=False
    )
    participant_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_participants.id", ondelete="CASCADE"), nullable=False
    )
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False)


class SpeakerTrack(Base):
    """One person (or one unresolved voice) across the whole meeting."""

    __tablename__ = "meetings_speaker_tracks"
    __table_args__ = (UniqueConstraint("meeting_id", "label", name="uq_track_label"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    label: Mapped[str] = mapped_column(String(32), nullable=False)  # stable: S1, S2 …
    display_name: Mapped[str] = mapped_column(String(300), nullable=False)
    participant_id: Mapped[int | None] = mapped_column(
        ForeignKey("meetings_participants.id", ondelete="SET NULL")
    )
    method: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float)
    # An LLM guess from context. Shown as "suggested", never applied (§5.5).
    suggested_name: Mapped[str | None] = mapped_column(String(300))


class Segment(Base):
    __tablename__ = "meetings_segments"
    __table_args__ = (Index("ix_segment_meeting_start", "meeting_id", "start_ms"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_meetings.id", ondelete="CASCADE"), nullable=False
    )
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    speaker_track_id: Mapped[int | None] = mapped_column(
        ForeignKey("meetings_speaker_tracks.id", ondelete="SET NULL")
    )
    # The provider's label inside its own chunk ("speaker_0" in chunk 3). Only
    # meaningful together with chunk_seq; kept for re-running speaker matching.
    chunk_seq: Mapped[int | None] = mapped_column(Integer)
    chunk_speaker: Mapped[str | None] = mapped_column(String(32))
    language: Mapped[str | None] = mapped_column(String(8))
    language_confidence: Mapped[float | None] = mapped_column(Float)
    text_verbatim: Mapped[str] = mapped_column(Text, default="", nullable=False)
    text_clean: Mapped[str | None] = mapped_column(Text)
    translations: Mapped[dict] = mapped_column(default=dict)
    asr_confidence: Mapped[float | None] = mapped_column(Float)
    overlap: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # A stretch that could not be transcribed. Shown, never hidden (§4.1).
    is_gap: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    words: Mapped[list] = mapped_column(default=list)

    meeting: Mapped[Meeting] = relationship(back_populates="segments")
    speaker: Mapped[SpeakerTrack | None] = relationship()


class Notes(TimestampMixin, Base):
    __tablename__ = "meetings_notes"
    __table_args__ = (UniqueConstraint("meeting_id", "version", name="uq_notes_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    language: Mapped[str | None] = mapped_column(String(8))
    # overview, chapters, decisions, action_items, open_questions, talk_time
    content: Mapped[dict] = mapped_column(default=dict)
    dropped_items: Mapped[list] = mapped_column(default=list)
    model: Mapped[str | None] = mapped_column(String(64))
    prompt_version: Mapped[str | None] = mapped_column(String(16))
    edited_by_human: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Fail closed: an LLM error is stored here, never as empty notes.
    error: Mapped[str | None] = mapped_column(Text)


class Artifact(TimestampMixin, Base):
    __tablename__ = "meetings_artifacts"
    __table_args__ = (
        UniqueConstraint("meeting_id", "name", "version", name="uq_artifact_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)  # e.g. transcript.docx
    kind: Mapped[str] = mapped_column(String(32), nullable=False)  # transcript, summary …
    path: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)


class Delivery(TimestampMixin, Base):
    __tablename__ = "meetings_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "meeting_id", "recipient", "artifact_version", "kind", name="uq_delivery_once"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    artifact_version: Mapped[int] = mapped_column(Integer, nullable=False)
    # notes: the notes email to an attendee; review_notice: "notes ready" to the organiser
    kind: Mapped[str] = mapped_column(String(16), default="notes", nullable=False)
    recipient: Mapped[str] = mapped_column(String(320), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(12), default="pending", nullable=False)
    approved_by: Mapped[str | None] = mapped_column(String(320))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)
    error: Mapped[str | None] = mapped_column(Text)


class StageRun(TimestampMixin, Base):
    """Pipeline bookkeeping: one row per (meeting, stage). See :mod:`meetings.jobs`."""

    __tablename__ = "meetings_stage_runs"
    __table_args__ = (UniqueConstraint("meeting_id", "stage", name="uq_stage_once"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(
        ForeignKey("meetings_meetings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(12), default="pending", nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    error: Mapped[str | None] = mapped_column(Text)
