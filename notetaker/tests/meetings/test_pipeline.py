"""Upload → transcript pipeline with fake audio tools and a fake transcriber."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from meetings.asr.base import AsrResult, AsrWord, TranscriptionError
from meetings.audio.ffmpeg import Silence
from meetings.config import Settings
from meetings.models import Chunk, Segment, StageRun
from meetings.pipeline import AudioTools, Pipeline

DURATION = 11 * 60_000  # → chunks cut at 5:00 and 10:00 … tail merged → 2 chunks


def fake_audio(volumes: dict[int, float] | None = None, default_peak: float = -6.0) -> AudioTools:
    """``volumes`` maps a chunk seq to its peak dB; others use ``default_peak``
    (loud enough to count as voice). Chunk files are written as ``<seq>``."""

    def normalise(src: Path, asr: Path, playback: Path) -> None:
        asr.write_bytes(b"flac")
        playback.write_bytes(b"ogg")

    def cut(src: Path, start: int, end: int, out: Path) -> None:
        out.write_bytes(f"{start}-{end}".encode())

    def measure_volume(path: Path) -> tuple[float, float]:
        peak = (volumes or {}).get(int(path.stem), default_peak)
        return peak - 15.0, peak

    return AudioTools(
        normalise=normalise,
        probe_duration_ms=lambda _p: DURATION,
        detect_silences=lambda _p, **_k: [Silence(299_000, 301_000)],
        cut=cut,
        measure_volume=measure_volume,
    )


class FakeTranscriber:
    name = "elevenlabs_scribe"

    def __init__(self, fail_seqs: set[int] | None = None) -> None:
        self.calls: list[int] = []
        self.fail_seqs = fail_seqs or set()

    def transcribe(self, audio: Path, hints):
        seq = int(audio.stem)
        self.calls.append(seq)
        if seq in self.fail_seqs:
            raise TranscriptionError("HTTP 503")
        words = [
            AsrWord(f"chunk{seq}", 10_000, 10_400, "speaker_0", 0.9),
            AsrWord(" ", 10_400, 10_450, None, kind="spacing"),
            AsrWord("hello", 10_450, 10_900, "speaker_0", 0.8),
        ]
        return AsrResult(words, "en", 0.99)


@pytest.fixture
def source(tmp_path) -> Path:
    path = tmp_path / "standup.m4a"
    path.write_bytes(b"recording")
    return path


@pytest.fixture
def make_pipeline(msession, mpolicy, tmp_path, notes_backend):
    def build(transcriber, audio=None):
        settings = Settings(media_dir=tmp_path / "media")
        return Pipeline(
            msession,
            settings,
            mpolicy,
            audio=audio or fake_audio(),
            transcriber_factory=lambda _n: transcriber,
            notes_backend=notes_backend,
        )

    return build


def _stages(session, meeting_id):
    return {
        r.stage: r.status
        for r in session.scalars(select(StageRun).where(StageRun.meeting_id == meeting_id))
    }


def test_silent_chunk_is_skipped_not_sent(msession, make_pipeline, source):
    # Two chunks (cut at 5:00); chunk 1 is silence → never sent to the provider,
    # kept as an empty done result. The meeting still succeeds on chunk 0.
    fake = FakeTranscriber()
    pipeline = make_pipeline(fake, audio=fake_audio(volumes={1: -80.0}))
    meeting = pipeline.create_upload(source, title="Standup", organiser_email="a@lab.test")
    pipeline.process(meeting)

    assert fake.calls == [0]  # the silent chunk was never transcribed (or billed)
    chunks = msession.scalars(select(Chunk).order_by(Chunk.seq)).all()
    assert all(c.status == "done" for c in chunks)
    assert chunks[1].result["words"] == []
    assert meeting.status in ("ready", "delivered")


def test_all_silent_meeting_ends_no_speech(msession, make_pipeline, source):
    fake = FakeTranscriber()
    pipeline = make_pipeline(fake, audio=fake_audio(default_peak=-90.0))
    meeting = pipeline.create_upload(source, title="Empty room", organiser_email="a@lab.test")
    outcome = pipeline.process(meeting)

    assert fake.calls == []  # nothing was ever sent to the model
    assert meeting.status == "no_speech"
    assert "no speech" in meeting.status_detail
    assert "notes" not in outcome  # stopped after stitch, before notes


def test_upload_end_to_end(msession, make_pipeline, source):
    fake = FakeTranscriber()
    pipeline = make_pipeline(fake)
    meeting = pipeline.create_upload(source, title="Weekly standup", organiser_email="a@lab.test")
    outcome = pipeline.process(meeting)

    assert set(outcome.values()) == {"done"}
    assert list(outcome) == [
        "ingest",
        "chunk",
        "transcribe",
        "stitch",
        "speakers",
        "notes",
        "exports",
        "publish",
        "deliver",
    ]
    assert meeting.status == "ready"
    assert meeting.consent_method == "upload"
    assert meeting.duration_ms == DURATION
    assert sorted(fake.calls) == [0, 1]
    segments = list(msession.scalars(select(Segment).order_by(Segment.start_ms)))
    assert [s.text_verbatim for s in segments] == ["chunk0 hello", "chunk1 hello"]
    # chunk 1 starts 5 s before the 5:00 cut, so its 10 s word lands at 5:05
    assert segments[1].start_ms == 295_000 + 10_000
    assert meeting.primary_language == "en"
    assert meeting.cost_usd > 0


def test_rerun_does_not_call_the_provider_again(msession, make_pipeline, source):
    fake = FakeTranscriber()
    pipeline = make_pipeline(fake)
    meeting = pipeline.create_upload(source)
    pipeline.process(meeting)
    cost = meeting.cost_usd
    assert pipeline.process(meeting) == dict.fromkeys(
        (
            "ingest",
            "chunk",
            "transcribe",
            "stitch",
            "speakers",
            "notes",
            "exports",
            "publish",
            "deliver",
        ),
        "skipped",
    )
    assert len(fake.calls) == 2 and meeting.cost_usd == cost


def test_restitch_reuses_stored_results(msession, make_pipeline, source):
    fake = FakeTranscriber()
    pipeline = make_pipeline(fake)
    meeting = pipeline.create_upload(source)
    pipeline.process(meeting)
    pipeline.process(meeting, from_stage="stitch")
    assert len(fake.calls) == 2
    assert msession.scalar(select(Segment).limit(1)) is not None


def test_failed_chunk_is_a_gap_and_is_retried_later(msession, make_pipeline, source):
    flaky = FakeTranscriber(fail_seqs={1})
    pipeline = make_pipeline(flaky)
    meeting = pipeline.create_upload(source)
    pipeline.process(meeting)
    gaps = list(msession.scalars(select(Segment).where(Segment.is_gap)))
    assert len(gaps) == 1 and gaps[0].chunk_seq == 1
    failed = msession.scalar(select(Chunk).where(Chunk.status == "failed"))
    assert failed.error == "HTTP 503"
    assert meeting.status == "ready" and "1 chunk(s) not transcribed" in meeting.status_detail

    flaky.fail_seqs.clear()
    pipeline.process(meeting, from_stage="transcribe")
    assert flaky.calls.count(0) == 1  # the good chunk was not sent (or billed) twice
    assert flaky.calls.count(1) == 2
    assert msession.scalar(select(Segment).where(Segment.is_gap)) is None


def test_sensitive_meeting_with_no_approved_provider_is_not_sent(
    msession, make_pipeline, mpolicy, source
):
    mpolicy.asr.sensitive_provider = None
    fake = FakeTranscriber()
    pipeline = make_pipeline(fake)
    meeting = pipeline.create_upload(source, title="Patient case review")
    assert meeting.sensitive is True  # from the title keyword
    outcome = pipeline.process(meeting)
    assert outcome["chunk"] == "failed"
    assert fake.calls == []
    assert meeting.status == "failed"
    run = msession.scalar(select(StageRun).where(StageRun.stage == "chunk"))
    assert "sensitive" in run.error


def test_sensitive_meeting_routes_to_sensitive_provider(
    msession, make_pipeline, mpolicy, source, notes_backend
):
    mpolicy.asr.sensitive_provider = "azure_speech"
    seen = []
    fake = FakeTranscriber()

    def factory(name):
        seen.append(name)
        return fake

    settings = Settings(media_dir=Path(source.parent) / "media")
    pipeline = Pipeline(
        msession,
        settings,
        mpolicy,
        audio=fake_audio(),
        transcriber_factory=factory,
        notes_backend=notes_backend,
    )
    meeting = pipeline.create_upload(source, sensitive=True)
    pipeline.process(meeting)
    assert seen == ["azure_speech"]


def test_unknown_stage_is_rejected(make_pipeline, source):
    pipeline = make_pipeline(FakeTranscriber())
    meeting = pipeline.create_upload(source)
    with pytest.raises(ValueError):
        pipeline.process(meeting, from_stage="nope")


def test_deliver_stage_sends_review_notice_only(msession, mpolicy, tmp_path, source, notes_backend):
    from tests.meetings.conftest import FakeMailer

    mailer = FakeMailer()
    pipeline = Pipeline(
        msession,
        Settings(media_dir=tmp_path / "media", smtp={"host": "", "from_address": ""}),
        mpolicy,
        audio=fake_audio(),
        transcriber_factory=lambda _n: FakeTranscriber(),
        notes_backend=notes_backend,
        mailer_factory=lambda: mailer,
    )
    meeting = pipeline.create_upload(source, organiser_email="boss@lab.test")
    assert pipeline.process(meeting)["deliver"] == "done"
    assert [m["Subject"] for m in mailer.sent] == ["Notes ready for review: standup"]
    assert meeting.status == "ready"  # nothing went to attendees


def test_deliver_stage_without_mailbox_is_a_no_op(msession, make_pipeline, source):
    pipeline = make_pipeline(FakeTranscriber())
    pipeline.settings.smtp.host = ""
    meeting = pipeline.create_upload(source, organiser_email="boss@lab.test")
    assert pipeline.process(meeting)["deliver"] == "done"


def test_all_chunks_failing_fails_the_stage(msession, make_pipeline, source):
    pipeline = make_pipeline(FakeTranscriber(fail_seqs={0, 1}))
    meeting = pipeline.create_upload(source)
    outcome = pipeline.process(meeting)
    assert outcome["transcribe"] == "failed" and "stitch" not in outcome
    assert meeting.status == "failed"
    assert msession.scalar(select(Segment)) is None  # nothing summarised or exported
