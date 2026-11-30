"""Stitching chunk results into one transcript, and language detection."""

from __future__ import annotations

from meetings.asr.base import AsrResult, AsrWord
from meetings.asr.stitch import stitch
from meetings.audio.chunker import ChunkPlan
from meetings.text.normalize import detect_language, display_persian, for_scoring


def w(text, start, end, speaker="speaker_0", conf=0.9):
    return AsrWord(text=text, start_ms=start, end_ms=end, speaker=speaker, confidence=conf)


def sp(start):
    return AsrWord(text=" ", start_ms=start, end_ms=start + 50, speaker=None, kind="spacing")


# Two chunks cut at 100 s with a 10 s overlap: chunk 0 = 0–105 s, chunk 1 = 95–200 s.
P0 = ChunkPlan(0, 0, 105_000, 0, 100_000)
P1 = ChunkPlan(1, 95_000, 200_000, 100_000, 200_000)


def test_words_in_overlap_appear_once():
    # "end" at meeting 98 s is in both chunks; "next" at 102 s too.
    r0 = AsrResult(
        [
            w("hello", 90_000, 90_500),
            sp(90_500),
            w("end", 98_000, 98_400),
            sp(98_400),
            w("next", 102_000, 102_300),
        ],
        "en",
    )
    # chunk 1 times are relative to 95 s
    r1 = AsrResult(
        [
            w("end", 3_000, 3_400),
            sp(3_400),
            w("next", 7_000, 7_300),
            sp(7_300),
            w("more", 20_000, 20_400),
        ],
        "en",
    )
    segments = stitch([(P1, r1), (P0, r0)])
    words = [word["w"] for seg in segments for word in seg.words]
    assert words == ["hello", "end", "next", "more"]
    assert segments[0].chunk_seq == 0 and segments[-1].chunk_seq == 1
    # "next" is kept from chunk 1 (7 s into a chunk starting at 95 s)
    nxt = next(s for s in segments if s.text == "next")
    assert nxt.chunk_seq == 1 and nxt.start_ms == 102_000  # on the meeting clock


def test_speaker_change_and_pause_split_segments():
    r0 = AsrResult(
        [
            w("a", 0, 300, "speaker_0"), sp(300), w("b", 400, 700, "speaker_0"),
            w("c", 800, 1000, "speaker_1"),
            w("d", 5000, 5300, "speaker_1"),  # 4 s pause
        ],
        "en",
    )  # fmt: skip
    segments = stitch([(P0, r0)])
    assert [(s.text, s.chunk_speaker) for s in segments] == [
        ("a b", "speaker_0"),
        ("c", "speaker_1"),
        ("d", "speaker_1"),
    ]


def test_failed_chunk_becomes_visible_gap():
    r0 = AsrResult([w("hi", 1000, 1200)], "en")
    segments = stitch([(P0, r0), (P1, None)])
    gap = segments[-1]
    assert gap.is_gap and (gap.start_ms, gap.end_ms) == (100_000, 200_000)


def test_segment_language_comes_from_its_own_letters():
    r0 = AsrResult(
        [w("سلام", 0, 400, "speaker_0"), sp(400), w("چطوری", 450, 900, "speaker_0"),
         w("How", 3000, 3200, "speaker_1"), sp(3200), w("are", 3250, 3400, "speaker_1")],
        "fa",
    )  # fmt: skip
    segments = stitch([(P0, r0)])
    assert [s.language for s in segments] == ["fa", "en"]


def test_detect_language():
    assert detect_language("نتیجه آزمایش پگاه آماده است") == "fa"
    assert detect_language("النتيجة جاهزة الحين يا طيبة") == "ar"
    assert detect_language("The CBC is ready") == "en"
    assert detect_language("123", fallback="fa") == "fa"


def test_display_persian_fixes_arabic_letters_and_zwnj():
    assert display_persian("مي ‌ خواهم كتاب") == "می‌خواهم کتاب"


def test_scoring_normalisation_ignores_spelling_variants():
    assert for_scoring("إنّ النتيجةَ جاهزة") == for_scoring("ان النتيجه جاهزه")
