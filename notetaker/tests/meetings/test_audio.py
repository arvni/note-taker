"""Chunk planning and ffmpeg log parsing (no binaries needed)."""

from __future__ import annotations

from meetings.audio.chunker import plan_chunks
from meetings.audio.ffmpeg import Silence, parse_silencedetect

MIN = 60_000


def _assert_cores_tile(plans, duration):
    assert plans[0].core_start_ms == 0
    assert plans[-1].core_end_ms == duration
    for a, b in zip(plans, plans[1:], strict=False):
        assert a.core_end_ms == b.core_start_ms  # no word can fall between cores


def test_short_meeting_is_one_chunk():
    plans = plan_chunks(4 * MIN, [], target_ms=5 * MIN)
    assert len(plans) == 1
    assert (plans[0].start_ms, plans[0].end_ms) == (0, 4 * MIN)


def test_cuts_at_target_when_there_is_no_silence():
    duration = 22 * MIN
    plans = plan_chunks(duration, [], target_ms=5 * MIN, overlap_ms=10_000)
    _assert_cores_tile(plans, duration)
    assert [p.core_end_ms for p in plans[:-1]] == [5 * MIN, 10 * MIN, 15 * MIN, 20 * MIN]


def test_cut_moves_to_nearest_silence_within_window():
    silences = [
        Silence(4 * MIN + 40_000, 4 * MIN + 42_000),
        Silence(5 * MIN + 20_000, 5 * MIN + 21_000),
    ]
    plans = plan_chunks(12 * MIN, silences, target_ms=5 * MIN, search_window_ms=45_000)
    # 4:41 is 19 s from 5:00; 5:20.5 is 20.5 s away
    assert plans[0].core_end_ms == 4 * MIN + 41_000


def test_silence_outside_window_is_ignored():
    silences = [Silence(3 * MIN, 3 * MIN + 2000)]
    plans = plan_chunks(12 * MIN, silences, target_ms=5 * MIN, search_window_ms=45_000)
    assert plans[0].core_end_ms == 5 * MIN


def test_overlap_is_centred_on_each_cut():
    plans = plan_chunks(11 * MIN, [], target_ms=5 * MIN, overlap_ms=10_000)
    first, second = plans[0], plans[1]
    assert first.end_ms == first.core_end_ms + 5000
    assert second.start_ms == second.core_start_ms - 5000
    assert first.end_ms - second.start_ms == 10_000


def test_short_tail_is_merged_into_last_chunk():
    plans = plan_chunks(5 * MIN + 30_000, [], target_ms=5 * MIN, min_tail_ms=60_000)
    assert len(plans) == 1


def test_chunks_never_exceed_the_recording():
    duration = 17 * MIN + 1234
    plans = plan_chunks(duration, [], target_ms=5 * MIN, overlap_ms=10_000)
    _assert_cores_tile(plans, duration)
    assert plans[0].start_ms == 0 and plans[-1].end_ms == duration


def test_parse_silencedetect_log():
    log = """
[silencedetect @ 0x1] silence_start: 1.5
[silencedetect @ 0x1] silence_end: 2.75 | silence_duration: 1.25
size=N/A time=00:00:10.00
[silencedetect @ 0x1] silence_start: -0.01
[silencedetect @ 0x1] silence_end: 0.4 | silence_duration: 0.41
[silencedetect @ 0x1] silence_start: 9.2
"""
    assert parse_silencedetect(log, duration_ms=10_000) == [
        Silence(1500, 2750),
        Silence(0, 400),
        Silence(9200, 10_000),
    ]


def test_trailing_silence_dropped_without_duration():
    assert parse_silencedetect("silence_start: 3.0") == []
