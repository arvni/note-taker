"""Speaker naming: timeline matching, cross-chunk linking, resolution, rename."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from meetings.models import Chunk, Meeting, Participant, Segment, SpeakerTimelineEntry, SpeakerTrack
from meetings.speakers.link import OverlapWord, link_across_chunks
from meetings.speakers.match import LabelMatch, TimelineSpan, match_labels
from meetings.speakers.resolve import resolve_tracks
from meetings.speakers.service import assign_speakers, rename_speaker

AHMED, SARA, ROOM = 1, 2, 3


# ----------------------------------------------------------------- matching
def test_clean_turns_are_named():
    spans = {(0, "speaker_0"): [(1000, 8000)], (0, "speaker_1"): [(9000, 20_000)]}
    timeline = [TimelineSpan(AHMED, 1600, 8600), TimelineSpan(SARA, 9600, 20_600)]
    matches = match_labels(spans, timeline, lag_ms=600)
    assert matches[(0, "speaker_0")].participant_id == AHMED
    assert matches[(0, "speaker_1")].participant_id == SARA
    assert matches[(0, "speaker_0")].share == pytest.approx(1.0)


def test_ui_lag_is_compensated():
    spans = {(0, "a"): [(0, 2000)]}
    late = [TimelineSpan(AHMED, 900, 2900)]  # highlight 0.9 s late
    assert match_labels(spans, late, lag_ms=0)[(0, "a")].participant_id is None  # 55% only
    assert match_labels(spans, late, lag_ms=900)[(0, "a")].participant_id == AHMED


def test_ambiguous_label_stays_unknown():
    spans = {(0, "a"): [(0, 10_000)]}
    timeline = [TimelineSpan(AHMED, 0, 5500), TimelineSpan(SARA, 5500, 10_000)]
    match = match_labels(spans, timeline, lag_ms=0)[(0, "a")]
    assert match.participant_id is None
    assert match.share == pytest.approx(0.55)


def test_always_lit_tile_does_not_hide_the_other_speaker():
    """Real call 2026-11-21: Ahmed's tile is lit through ~90% of all speech (noisy
    mic / same room); Sara's only when she talks. Sara's voice overlaps Ahmed's
    highlight more (80% vs 70%), but only Sara is lit *more than usual*."""
    ahmed_voice = [(0, 20_000), (30_000, 50_000), (60_000, 80_000)]
    sara_voice = [(20_000, 30_000), (50_000, 60_000)]
    spans = {(0, "speaker_0"): ahmed_voice, (0, "speaker_1"): sara_voice}
    timeline = [
        TimelineSpan(AHMED, 0, 27_000),  # lit through most of Sara's first turn
        TimelineSpan(AHMED, 30_000, 59_000),  # ... and of her second
        TimelineSpan(AHMED, 60_000, 80_000),
        TimelineSpan(SARA, 1_000, 3_000),  # a blip while Ahmed talks
        TimelineSpan(SARA, 22_000, 29_000),
        TimelineSpan(SARA, 52_000, 59_000),
    ]
    matches = match_labels(spans, timeline, lag_ms=0)
    assert matches[(0, "speaker_0")].participant_id == AHMED
    sara = matches[(0, "speaker_1")]
    assert sara.participant_id == SARA and sara.share == pytest.approx(0.7)


def test_two_always_lit_tiles_still_name_nobody():
    spans = {(0, "a"): [(0, 10_000)], (0, "b"): [(10_000, 20_000)]}
    timeline = [TimelineSpan(AHMED, 0, 20_000), TimelineSpan(SARA, 0, 20_000)]
    matches = match_labels(spans, timeline, lag_ms=0)
    assert matches[(0, "a")].participant_id is None and matches[(0, "b")].participant_id is None


def test_no_timeline_names_nobody():
    matches = match_labels({(0, "a"): [(0, 1000)]}, [], lag_ms=0)
    assert matches[(0, "a")].participant_id is None


# ------------------------------------------------------------------ linking
def test_same_words_in_overlap_link_labels():
    left, right = (0, "speaker_1"), (1, "speaker_0")
    words = {
        0: [OverlapWord(left, "results", 296_000), OverlapWord(left, "ready", 296_500)],
        1: [OverlapWord(right, "Results", 296_100), OverlapWord(right, "ready", 296_550)],
    }
    assert link_across_chunks(words, {0: (295_000, 305_000)}) == [(left, right)]


def test_one_shared_word_is_not_enough():
    words = {
        0: [OverlapWord((0, "a"), "yes", 296_000)],
        1: [OverlapWord((1, "b"), "yes", 296_000)],
    }
    assert link_across_chunks(words, {0: (295_000, 305_000)}) == []


# --------------------------------------------------------------- resolution
def _m(pid, share=0.9, speech=20_000):
    return LabelMatch(pid, share, share, speech)


def test_labels_reset_per_chunk_but_names_do_not():
    keys = [(0, "speaker_0"), (0, "speaker_1"), (1, "speaker_0")]
    matches = {keys[0]: _m(SARA), keys[1]: _m(AHMED), keys[2]: _m(AHMED)}
    specs = resolve_tracks(keys, matches, [], {AHMED: "Ahmed", SARA: "Dr. Sara"}, has_timeline=True)
    assert specs[(0, "speaker_1")].display_name == specs[(1, "speaker_0")].display_name == "Ahmed"
    assert specs[(0, "speaker_0")].label == "P2"


def test_overlap_link_carries_a_name_to_an_unmatched_label():
    keys = [(0, "a"), (1, "b")]
    matches = {keys[0]: _m(AHMED), keys[1]: _m(None, 0.4)}
    specs = resolve_tracks(keys, matches, [(keys[0], keys[1])], {AHMED: "Ahmed"}, has_timeline=True)
    assert specs[(1, "b")].display_name == "Ahmed"
    assert specs[(1, "b")].method == "overlap_link"


def test_unknown_voice_keeps_one_number_across_chunks():
    keys = [(0, "a"), (0, "b"), (1, "x"), (1, "y")]
    matches = {k: _m(None, 0.3) for k in keys}
    links = [((0, "b"), (1, "x"))]
    specs = resolve_tracks(keys, matches, links, {}, has_timeline=True)
    assert specs[(0, "b")].display_name == specs[(1, "x")].display_name == "Unknown speaker 2"
    assert specs[(1, "y")].display_name == "Unknown speaker 3"


def test_upload_without_timeline_uses_plain_speaker_numbers():
    specs = resolve_tracks([(0, "a")], {(0, "a"): _m(None, 0)}, [], {}, has_timeline=False)
    assert specs[(0, "a")].display_name == "Speaker 1"


def test_meeting_room_device_splits_into_sub_speakers():
    keys = [(0, "a"), (0, "b")]
    matches = {keys[0]: _m(ROOM), keys[1]: _m(ROOM)}
    specs = resolve_tracks(keys, matches, [], {ROOM: "Room 3"}, has_timeline=True)
    assert specs[(0, "a")].display_name == "Room 3 · Speaker 1"
    assert specs[(0, "b")].display_name == "Room 3 · Speaker 2"


def test_short_second_label_is_not_mistaken_for_a_room():
    keys = [(0, "a"), (0, "b")]
    matches = {keys[0]: _m(AHMED), keys[1]: _m(AHMED, speech=3000)}
    specs = resolve_tracks(keys, matches, [], {AHMED: "Ahmed"}, has_timeline=True)
    assert {s.display_name for s in specs.values()} == {"Ahmed"}


# ------------------------------------------------------------- DB + rename
@pytest.fixture
def meeting_with_transcript(msession):
    meeting = Meeting(platform="google_meet", title="Ops")
    msession.add(meeting)
    msession.flush()
    ahmed = Participant(meeting_id=meeting.id, display_name="Ahmed")
    sara = Participant(meeting_id=meeting.id, display_name="Dr. Sara")
    msession.add_all([ahmed, sara])
    msession.flush()
    mid = meeting.id

    def seg(start, end, label, text):
        return Segment(
            meeting_id=mid,
            start_ms=start,
            end_ms=end,
            chunk_seq=0,
            chunk_speaker=label,
            text_verbatim=text,
            words=[{"s": start, "e": end}],
        )

    def lit(pid, start, end):
        return SpeakerTimelineEntry(meeting_id=mid, participant_id=pid, start_ms=start, end_ms=end)

    chunk = Chunk(
        meeting_id=mid, seq=0, start_ms=0, end_ms=60_000, provider="p", status="done", attempts=1
    )
    chunk.result = {"words": []}
    msession.add_all(
        [
            chunk,
            seg(1000, 9000, "speaker_0", "hi"),
            seg(10_000, 19_000, "speaker_1", "hello"),
            seg(30_000, 31_000, "speaker_2", "hm"),
            lit(sara.id, 1600, 9600),
            lit(ahmed.id, 10_600, 19_600),
        ]
    )
    msession.commit()
    return meeting


def _names(session, meeting):
    rows = session.scalars(
        select(Segment).where(Segment.meeting_id == meeting.id).order_by(Segment.start_ms)
    )
    return [s.speaker.display_name for s in rows]


def test_assign_speakers_names_segments(msession, mpolicy, meeting_with_transcript):
    assign_speakers(msession, meeting_with_transcript, mpolicy)
    assert _names(msession, meeting_with_transcript) == ["Dr. Sara", "Ahmed", "Unknown speaker 1"]


def test_rename_applies_everywhere_and_survives_rerun(msession, mpolicy, meeting_with_transcript):
    m = meeting_with_transcript
    assign_speakers(msession, m, mpolicy)
    rename_speaker(msession, m, "U1", "  Fatma   Al-Harthy ")
    assign_speakers(msession, m, mpolicy)
    assert _names(msession, m)[-1] == "Fatma Al-Harthy"
    track = msession.scalar(select(SpeakerTrack).where(SpeakerTrack.label == "U1"))
    assert track.method == "manual"


def test_rename_rejects_unknown_label_and_empty_name(msession, mpolicy, meeting_with_transcript):
    assign_speakers(msession, meeting_with_transcript, mpolicy)
    with pytest.raises(LookupError):
        rename_speaker(msession, meeting_with_transcript, "U9", "x")
    with pytest.raises(ValueError):
        rename_speaker(msession, meeting_with_transcript, "U1", "   ")
