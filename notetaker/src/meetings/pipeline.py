"""Stage orchestration for one meeting (spec §4).

    ingest → chunk → transcribe → stitch → speakers → notes → exports → deliver

Each stage runs through :func:`meetings.jobs.run_stage`, so it is idempotent and
a failure stops only this meeting. Audio tools and the transcriber are injected
so tests run without ffmpeg or network.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from common.timeutil import utcnow
from meetings.asr.base import AsrResult, AsrWord, Transcriber, TranscriptionError
from meetings.asr.providers import build_transcriber, hints_for, is_sensitive, provider_for
from meetings.asr.stitch import stitch
from meetings.audio import ffmpeg
from meetings.audio.chunker import ChunkPlan, plan_chunks
from meetings.config import MeetingsPolicy, Settings
from meetings.delivery.mailer import Mailer, MailerUnavailable, build_mailer
from meetings.delivery.service import auto_deliver
from meetings.exports.service import render_exports
from meetings.fathom_keys import with_fathom_keys
from meetings.jobs import reset_stages, run_stage
from meetings.media import MediaStore, sha256_file
from meetings.models import Capture, Chunk, Delivery, Meeting, Segment
from meetings.notes.llm import AnthropicNotesBackend, NotesBackend
from meetings.notes.service import create_notes
from meetings.speakers.service import assign_speakers

logger = logging.getLogger(__name__)

STAGES: tuple[str, ...] = (
    "ingest",
    "chunk",
    "transcribe",
    "stitch",
    "speakers",
    "notes",
    "exports",
    "publish",
    "deliver",
)


@dataclass
class AudioTools:
    """The ffmpeg operations the pipeline needs. Replaced by fakes in tests."""

    normalise: Callable[[Path, Path, Path], None] = ffmpeg.normalise
    probe_duration_ms: Callable[[Path], int] = ffmpeg.probe_duration_ms
    detect_silences: Callable[..., list[ffmpeg.Silence]] = ffmpeg.detect_silences
    cut: Callable[[Path, int, int, Path], None] = ffmpeg.cut
    measure_volume: Callable[[Path], tuple[float, float]] = ffmpeg.measure_volume


def result_to_dict(result: AsrResult) -> dict:
    """Provider-neutral form stored on the chunk, so stitching can be re-run
    without calling (or paying) the provider again."""
    return {
        "language": result.language,
        "language_probability": result.language_probability,
        "words": [asdict(word) for word in result.words],
    }


def result_from_dict(data: dict) -> AsrResult:
    return AsrResult(
        words=[AsrWord(**word) for word in data.get("words", [])],
        language=data.get("language"),
        language_probability=data.get("language_probability"),
    )


class Pipeline:
    def __init__(
        self,
        session: Session,
        settings: Settings,
        policy: MeetingsPolicy,
        *,
        audio: AudioTools | None = None,
        transcriber_factory: Callable[[str], Transcriber] | None = None,
        notes_backend: NotesBackend | None = None,
        mailer_factory: Callable[[], Mailer] | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.policy = policy
        self.media = MediaStore(settings.media_dir)
        self.audio = audio or AudioTools()
        self._notes_backend = notes_backend
        self._mailer_factory = mailer_factory or (lambda: build_mailer(settings.smtp))
        self._transcriber_factory = transcriber_factory or (
            lambda name: build_transcriber(name, with_fathom_keys(settings), policy)
        )

    # ------------------------------------------------------------------ entry
    def create_upload(
        self,
        source: Path,
        *,
        title: str = "",
        language_hint: str | None = None,
        sensitive: bool | None = None,
        organiser_email: str | None = None,
    ) -> Meeting:
        """An uploaded recording. Uploading it is the organiser's consent act."""
        meeting = Meeting(
            platform="upload",
            title=title or source.stem,
            organiser_email=organiser_email,
            language_hint=language_hint,
            status="captured",
            consent_method="upload",
            consent_by=organiser_email,
            consent_at=utcnow(),
        )
        meeting.sensitive = (
            sensitive
            if sensitive is not None
            else is_sensitive(meeting.title, self.policy.asr.sensitive_keywords)
        )
        self.session.add(meeting)
        self.session.flush()
        stored = self.media.import_source(meeting.uid, source)
        self.session.add(
            Capture(
                meeting_id=meeting.id,
                source_path=str(stored),
                audio_path="",
                sha256=sha256_file(stored),
                duration_ms=0,
            )
        )
        self.session.commit()
        return meeting

    def process(self, meeting: Meeting, *, from_stage: str | None = None) -> dict[str, str]:
        if from_stage is not None:
            if from_stage not in STAGES:
                raise ValueError(f"unknown stage {from_stage!r}; stages are {STAGES}")
            reset_stages(self.session, meeting.id, list(STAGES[STAGES.index(from_stage) :]))
            self.session.commit()

        meeting.status = "processing"
        self.session.commit()
        outcome: dict[str, str] = {}
        for stage in STAGES:
            work = getattr(self, f"_stage_{stage}")
            status = run_stage(self.session, meeting.id, stage, lambda w=work: w(meeting))
            outcome[stage] = status
            if status in ("failed", "busy"):
                meeting.status = "failed" if status == "failed" else meeting.status
                meeting.status_detail = f"stage {stage} {status}"
                self.session.commit()
                return outcome
            # Nobody spoke while the bot was in the room: a real, non-error
            # outcome. Stop before notes so an empty transcript is never sent to
            # the model or surfaced as a failure.
            if stage == "stitch" and not self._has_speech(meeting):
                meeting.status = "no_speech"
                meeting.status_detail = "no speech was recorded in this meeting"
                self.session.commit()
                return outcome
        sent = self.session.scalar(
            select(Delivery.id).where(
                Delivery.meeting_id == meeting.id,
                Delivery.kind == "notes",
                Delivery.status == "sent",
            )
        )
        meeting.status = "delivered" if sent else "ready"
        failed = [
            c.seq
            for c in self.session.scalars(
                select(Chunk).where(Chunk.meeting_id == meeting.id, Chunk.status == "failed")
            )
        ]
        meeting.status_detail = (
            f"{len(failed)} chunk(s) not transcribed ({failed}); "
            "retry with: meetings process <id> --from-stage transcribe"
            if failed
            else None
        )
        self.session.commit()
        return outcome

    def _has_speech(self, meeting: Meeting) -> bool:
        """Any stitched segment that carries words (not a silence gap)."""
        seg = self.session.scalar(
            select(Segment.id).where(
                Segment.meeting_id == meeting.id,
                Segment.is_gap.is_(False),
                Segment.text_verbatim != "",
            )
        )
        return seg is not None

    # ----------------------------------------------------------------- stages
    def _capture(self, meeting: Meeting) -> Capture:
        capture = self.session.scalar(select(Capture).where(Capture.meeting_id == meeting.id))
        if capture is None:
            raise RuntimeError("meeting has no capture")
        return capture

    def _stage_ingest(self, meeting: Meeting) -> None:
        capture = self._capture(meeting)
        folder = self.media.meeting_dir(meeting.uid)
        source = Path(capture.source_path or capture.audio_path)
        asr_path, playback_path = folder / "audio.flac", folder / "playback.ogg"
        self.audio.normalise(source, asr_path, playback_path)
        capture.audio_path = str(asr_path)
        capture.playback_path = str(playback_path)
        capture.duration_ms = self.audio.probe_duration_ms(asr_path)
        meeting.duration_ms = capture.duration_ms

    def _stage_chunk(self, meeting: Meeting) -> None:
        capture = self._capture(meeting)
        provider = provider_for(meeting, self.policy)
        self.session.execute(delete(Chunk).where(Chunk.meeting_id == meeting.id))
        cfg = self.policy.chunking
        silences = self.audio.detect_silences(
            Path(capture.audio_path),
            min_silence_s=cfg.min_silence_seconds,
            duration_ms=capture.duration_ms,
        )
        plans = plan_chunks(
            capture.duration_ms,
            silences,
            target_ms=cfg.target_seconds * 1000,
            overlap_ms=cfg.overlap_seconds * 1000,
            search_window_ms=cfg.search_window_seconds * 1000,
        )
        folder = self.media.chunks_dir(meeting.uid)
        for plan in plans:
            out = folder / f"{plan.seq:04d}.flac"
            self.audio.cut(Path(capture.audio_path), plan.start_ms, plan.end_ms, out)
            self.session.add(
                Chunk(
                    meeting_id=meeting.id,
                    seq=plan.seq,
                    start_ms=plan.start_ms,
                    end_ms=plan.end_ms,
                    path=str(out),
                    sha256=sha256_file(out),
                    provider=provider,
                    status="pending",
                    attempts=0,
                    result={
                        "core_start_ms": plan.core_start_ms,
                        "core_end_ms": plan.core_end_ms,
                    },
                )
            )

    def _stage_transcribe(self, meeting: Meeting) -> None:
        chunks = list(
            self.session.scalars(
                select(Chunk)
                .where(Chunk.meeting_id == meeting.id, Chunk.status != "done")
                .order_by(Chunk.seq)
            )
        )
        if not chunks:
            return
        transcriber = self._transcriber_factory(chunks[0].provider)
        hints = hints_for(meeting, self.policy)

        # Voice gate: measure each chunk's peak level first and never spend ASR
        # credits on silence. A chunk with no voice is kept as an empty (done)
        # result; only chunks that actually contain sound are sent to the model.
        asr = self.policy.asr
        voiced: list[Chunk] = []
        for chunk in chunks:
            if asr.skip_silent_chunks:
                _, peak_db = self.audio.measure_volume(Path(chunk.path))
                if peak_db < asr.voice_floor_db:
                    core = {k: v for k, v in (chunk.result or {}).items() if k.startswith("core_")}
                    chunk.result = {**core, **result_to_dict(AsrResult(words=[]))}
                    chunk.status = "done"
                    chunk.error = None
                    logger.info(
                        "chunk %s of meeting %s is silent (peak %.1f dB); skipped ASR",
                        chunk.seq, meeting.id, peak_db,
                    )  # fmt: skip
                    self.session.commit()
                    continue
            voiced.append(chunk)
        if not voiced:
            return

        def call(path: str) -> AsrResult:
            return transcriber.transcribe(Path(path), hints)

        # Network calls run in threads; every database write stays on this thread.
        workers = max(1, self.policy.chunking.parallel_uploads)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(call, chunk.path): chunk for chunk in voiced}
            for future in as_completed(futures):
                chunk = futures[future]
                chunk.attempts += 1
                try:
                    result = future.result()
                except TranscriptionError as exc:
                    chunk.status = "failed"
                    chunk.error = str(exc)
                    logger.warning("chunk %s of meeting %s failed: %s", chunk.seq, meeting.id, exc)
                else:
                    core = {k: v for k, v in (chunk.result or {}).items() if k.startswith("core_")}
                    chunk.result = {**core, **result_to_dict(result)}
                    chunk.status = "done"
                    chunk.error = None
                    hours = (chunk.end_ms - chunk.start_ms) / 3_600_000
                    meeting.cost_usd += hours * self.policy.budget.asr_usd_per_hour
                self.session.commit()

        # Some gaps are fine (marked, retryable); a transcript with no speech at all
        # is not a result. Fail the stage so nothing downstream summarises silence.
        done = self.session.scalar(
            select(Chunk.id).where(Chunk.meeting_id == meeting.id, Chunk.status == "done")
        )
        if done is None:
            first = next((c.error for c in chunks if c.error), "unknown error")
            raise TranscriptionError(f"no chunk could be transcribed: {first}")

    def _stage_stitch(self, meeting: Meeting) -> None:
        self.session.execute(delete(Segment).where(Segment.meeting_id == meeting.id))
        chunks = self.session.scalars(
            select(Chunk).where(Chunk.meeting_id == meeting.id).order_by(Chunk.seq)
        )
        pairs: list[tuple[ChunkPlan, AsrResult | None]] = []
        for chunk in chunks:
            data = chunk.result or {}
            plan = ChunkPlan(
                seq=chunk.seq,
                start_ms=chunk.start_ms,
                end_ms=chunk.end_ms,
                core_start_ms=data.get("core_start_ms", chunk.start_ms),
                core_end_ms=data.get("core_end_ms", chunk.end_ms),
            )
            pairs.append((plan, result_from_dict(data) if chunk.status == "done" else None))

        weights: Counter[str] = Counter()
        for draft in stitch(pairs):
            self.session.add(
                Segment(
                    meeting_id=meeting.id,
                    start_ms=draft.start_ms,
                    end_ms=draft.end_ms,
                    chunk_seq=draft.chunk_seq,
                    chunk_speaker=draft.chunk_speaker,
                    language=draft.language,
                    language_confidence=draft.language_confidence,
                    text_verbatim=draft.text,
                    asr_confidence=draft.asr_confidence,
                    is_gap=draft.is_gap,
                    words=draft.words,
                )
            )
            if draft.language and not draft.is_gap:
                weights[draft.language] += draft.end_ms - draft.start_ms
        meeting.primary_language = weights.most_common(1)[0][0] if weights else None

    def _stage_speakers(self, meeting: Meeting) -> None:
        log = self.media.root / meeting.uid / "bot" / "streams" / "streams.jsonl"
        assign_speakers(
            self.session, meeting, self.policy, streams_log=log if log.exists() else None
        )

    def _stage_notes(self, meeting: Meeting) -> None:
        if self.policy.llm.provider == "disabled":
            return
        backend = self._notes_backend or AnthropicNotesBackend(
            with_fathom_keys(self.settings).anthropic
        )
        create_notes(self.session, meeting, self.policy, backend)

    def _stage_exports(self, meeting: Meeting) -> None:
        render_exports(self.session, meeting, self.policy, self.media)

    def _stage_publish(self, meeting: Meeting) -> None:
        """Into fathom's Recordings folder, when one is configured."""
        if self.settings.recordings_dir is None:
            return
        from meetings.publish import notify_fathom, publish_recording

        if publish_recording(self.session, meeting, self.settings.recordings_dir):
            # Best effort: if fathom is down the bot pool retries; never fails the stage.
            notify_fathom(self.session, meeting, self.settings)

    def _stage_deliver(self, meeting: Meeting) -> None:
        """Per ``delivery.mode``; by default only the "ready for review" notice.

        Inside fathom (``fathom_url`` set) fathom sends all email: skipped here.
        """
        if self.settings.fathom_url:
            return
        try:
            mailer = self._mailer_factory()
        except MailerUnavailable as exc:
            logger.info("deliver: no outbound mailbox configured (%s); review page only", exc)
            return
        auto_deliver(
            self.session, meeting, mailer=mailer, settings=self.settings, policy=self.policy
        )
