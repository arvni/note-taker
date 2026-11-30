"""Integration: the real ffmpeg on generated audio (skipped without ffmpeg)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from meetings.audio import ffmpeg
from meetings.audio.chunker import plan_chunks
from meetings.config import Settings
from meetings.models import Chunk
from meetings.pipeline import Pipeline
from tests.meetings.test_pipeline import FakeTranscriber

pytestmark = pytest.mark.skipif(not ffmpeg.available(), reason="ffmpeg not installed")

TOTAL_S, GAP_START_S, GAP_S = 660, 290, 2


@pytest.fixture(scope="module")
def recording(tmp_path_factory) -> Path:
    """11 min of tone with 2 s of digital silence at 4:50, as AAC in .m4a."""
    out = tmp_path_factory.mktemp("rec") / "meeting.m4a"
    tail = TOTAL_S - GAP_START_S - GAP_S
    graph = (
        f"sine=f=440:r=48000:d={GAP_START_S}[a];"
        f"anullsrc=r=48000:cl=mono,atrim=duration={GAP_S}[b];"
        f"sine=f=660:r=48000:d={tail}[c];"
        "[a][b][c]concat=n=3:v=0:a=1[out]"
    )
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-filter_complex", graph, "-map", "[out]",
         "-c:a", "aac", "-b:a", "48k", str(out)],
        check=True, capture_output=True,
    )  # fmt: skip
    return out


def test_normalise_probe_and_silence(recording, tmp_path):
    asr, playback = tmp_path / "asr.flac", tmp_path / "play.opus"
    ffmpeg.normalise(recording, asr, playback)
    assert asr.stat().st_size > 0 and playback.stat().st_size > 0
    duration = ffmpeg.probe_duration_ms(asr)
    assert abs(duration - TOTAL_S * 1000) < 200
    silences = ffmpeg.detect_silences(asr, min_silence_s=0.4, duration_ms=duration)
    near_gap = [s for s in silences if abs(s.mid_ms - (GAP_START_S + GAP_S / 2) * 1000) < 500]
    assert near_gap, silences


def test_cut_produces_chunks_of_planned_length(recording, tmp_path):
    asr = tmp_path / "asr.flac"
    ffmpeg.normalise(recording, asr, tmp_path / "play.opus")
    duration = ffmpeg.probe_duration_ms(asr)
    silences = ffmpeg.detect_silences(asr, min_silence_s=0.4, duration_ms=duration)
    plans = plan_chunks(duration, silences)
    # 660 s: first cut moves to the silence (~291 s), next at +300 s; 69 s tail is kept
    assert len(plans) == 3
    assert abs(plans[0].core_end_ms - 291_000) < 500
    for plan in plans:
        out = tmp_path / f"{plan.seq}.flac"
        ffmpeg.cut(asr, plan.start_ms, plan.end_ms, out)
        assert abs(ffmpeg.probe_duration_ms(out) - (plan.end_ms - plan.start_ms)) < 100


def test_pipeline_with_real_ffmpeg(msession, mpolicy, tmp_path, recording, notes_backend):
    fake = FakeTranscriber()
    pipeline = Pipeline(
        msession,
        Settings(media_dir=tmp_path / "media"),
        mpolicy,
        transcriber_factory=lambda _n: fake,
        notes_backend=notes_backend,
    )
    meeting = pipeline.create_upload(recording, title="Real audio")
    outcome = pipeline.process(meeting)
    assert set(outcome.values()) == {"done"}, outcome
    assert abs(meeting.duration_ms - TOTAL_S * 1000) < 200
    chunks = msession.query(Chunk).filter_by(meeting_id=meeting.id).order_by(Chunk.seq).all()
    assert [c.status for c in chunks] == ["done", "done", "done"]
    assert sorted(fake.calls) == [0, 1, 2]
    exports = pipeline.media.meeting_dir(meeting.uid) / "exports" / "v1"
    assert (exports / "transcript.pdf").read_bytes().startswith(b"%PDF")
