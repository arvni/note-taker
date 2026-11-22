"""Speaker naming from the per-stream level log (who spoke from which device)."""

from __future__ import annotations

import json

from sqlalchemy import select

from meetings.models import Segment
from meetings.speakers.devices import device_spans, device_timeline, map_devices, read_levels
from meetings.speakers.match import TimelineSpan
from meetings.speakers.service import assign_speakers

ARVIN, KHAMIS = 1, 2


def levels(t_ms, *pairs, slot="slot-1"):
    """One 250 ms sample; ``pairs`` are (csrc, level) forwarded on one slot track."""
    rows = [{"id": slot, "kind": "ssrc", "source": 999, "level": 0.5}]
    rows += [{"id": slot, "kind": "csrc", "source": src, "level": lvl} for src, lvl in pairs]
    return {"type": "levels", "t_ms": t_ms, "rows": rows}


def talk(source, start, end, level=0.2, echo=None):
    """Samples where ``source`` talks; ``echo`` = (other source, its quieter level)."""
    out = []
    for t in range(start, end, 250):
        pairs = [(source, level)] + ([echo] if echo else [])
        out.append(levels(t, *pairs))
    return out


def test_loudest_source_wins_and_csrc_beats_slot_ssrc():
    samples = talk(11, 0, 2000, echo=(22, 0.05)) + talk(22, 3000, 4000)
    spans = device_spans(samples, min_level=0.01)
    assert spans == {"csrc:11": [(0, 2000)], "csrc:22": [(3000, 4000)]}


def test_quiet_samples_are_silence_and_short_pauses_bridge():
    samples = talk(11, 0, 1000) + talk(11, 1000, 1250, level=0.001) + talk(11, 1250, 2000)
    assert device_spans(samples, min_level=0.01, gap_ms=500) == {"csrc:11": [(0, 2000)]}
    assert device_spans(samples, min_level=0.01, gap_ms=0)["csrc:11"] == [(0, 1000), (1250, 2000)]


def test_without_csrc_the_track_ssrc_is_the_device():
    sample = {"type": "levels", "t_ms": 0, "rows": [
        {"id": "a", "kind": "ssrc", "source": 5, "level": 0.3},
        {"id": "b", "kind": "ssrc", "source": 6, "level": 0.1},
    ]}  # fmt: skip
    assert device_spans([sample]) == {"ssrc:5": [(0, 250)]}


def test_echo_lit_tile_does_not_steal_the_device():
    """The real failure: Arvin's tile lit (echo) during all of Khamis's speech."""
    spans = {"csrc:K": [(0, 20_000)], "csrc:A": [(25_000, 35_000)]}
    tiles = [
        TimelineSpan(KHAMIS, 0, 20_000),
        TimelineSpan(ARVIN, 0, 18_000),  # echo: 90% of Khamis's speech
        TimelineSpan(ARVIN, 25_000, 35_000),
    ]
    owners = map_devices(spans, tiles, lag_ms=0, min_share=0.6, min_margin=0.2)
    assert owners == {"csrc:K": KHAMIS, "csrc:A": ARVIN}


def test_unclear_device_stays_unnamed_and_reconnect_keeps_name():
    spans = {
        "csrc:K": [(0, 10_000)],
        "csrc:K2": [(40_000, 50_000)],  # Khamis reconnected: new source
        "csrc:X": [(60_000, 70_000)],  # nobody's tile lit
    }
    tiles = [TimelineSpan(KHAMIS, 0, 10_000), TimelineSpan(KHAMIS, 40_000, 50_000)]
    owners = map_devices(spans, tiles, lag_ms=0, min_share=0.6, min_margin=0.2)
    assert owners == {"csrc:K": KHAMIS, "csrc:K2": KHAMIS}
    assert device_timeline(spans, owners) == [
        TimelineSpan(KHAMIS, 0, 10_000), TimelineSpan(KHAMIS, 40_000, 50_000)
    ]  # fmt: skip


def test_read_levels_skips_other_rows_and_broken_lines(tmp_path):
    log = tmp_path / "streams.jsonl"
    log.write_text(
        json.dumps({"type": "track", "id": "x"}) + "\n"
        + json.dumps(levels(0, (1, 0.2))) + "\n" + '{"type": "lev'
    )  # fmt: skip
    assert [r["t_ms"] for r in read_levels(log)] == [0]
    assert read_levels(tmp_path / "missing.jsonl") == []


def test_room_voices_and_echo_named_by_device(msession, mpolicy, tmp_path):
    """Khamis's room has two people; Arvin's tile echoes them. Arvin keeps his own lines."""
    from meetings.models import Chunk, Meeting, Participant, SpeakerTimelineEntry

    meeting = Meeting(title="Ops", platform="meet", status="captured")
    msession.add(meeting)
    msession.flush()
    arvin = Participant(meeting_id=meeting.id, display_name="Arvin")
    khamis = Participant(meeting_id=meeting.id, display_name="Khamis")
    msession.add_all([arvin, khamis])
    msession.flush()
    mid = meeting.id

    def seg(start, end, label):
        return Segment(
            meeting_id=mid, start_ms=start, end_ms=end, chunk_seq=0, chunk_speaker=label,
            text_verbatim=label, words=[{"s": start, "e": end}],
        )  # fmt: skip

    def lit(p, start, end):
        return SpeakerTimelineEntry(meeting_id=mid, participant_id=p.id, start_ms=start, end_ms=end)

    chunk = Chunk(meeting_id=mid, seq=0, start_ms=0, end_ms=90_000, provider="p", status="done",
                  attempts=1)  # fmt: skip
    chunk.result = {"words": []}
    msession.add_all([
        chunk,
        seg(0, 20_000, "speaker_0"),  # Khamis
        seg(20_000, 40_000, "speaker_1"),  # his colleague, same device
        seg(40_000, 60_000, "speaker_2"),  # Arvin
        lit(khamis, 600, 40_600),
        lit(arvin, 600, 40_600),  # echo: Arvin's tile lit the whole time
        lit(arvin, 40_600, 60_600),
    ])  # fmt: skip
    msession.commit()

    # Tiles alone: speaker_0/1 overlap Khamis and Arvin equally -> unnamed.
    assign_speakers(msession, meeting, mpolicy)
    order = select(Segment).where(Segment.meeting_id == mid).order_by(Segment.start_ms)
    rows = msession.scalars(order)
    assert [s.speaker.display_name for s in rows][:2] == ["Unknown speaker 1", "Unknown speaker 2"]

    log = tmp_path / "streams.jsonl"
    samples = talk(7, 0, 40_000, echo=(8, 0.03)) + talk(8, 40_000, 60_000)
    log.write_text("".join(json.dumps(s) + "\n" for s in samples))
    assign_speakers(msession, meeting, mpolicy, streams_log=log)
    msession.commit()
    rows = list(msession.scalars(
        select(Segment).where(Segment.meeting_id == mid).order_by(Segment.start_ms)
    ))  # fmt: skip
    assert [s.speaker.display_name for s in rows] == [
        "Khamis · Speaker 1", "Khamis · Speaker 2", "Arvin"
    ]  # fmt: skip
    assert {s.speaker.method for s in rows} == {"device"}
