"""Chunk results → one meeting transcript (spec §4.1 step 5).

Pure function. For each chunk:

1. shift word times by the chunk's ``start_ms`` onto the meeting clock;
2. keep only words whose midpoint lies inside the chunk's **core** range, so
   words in the shared overlap appear exactly once (see :mod:`chunker`);
3. a chunk with no result becomes a visible **gap** segment over its core range.

Words are then grouped into segments: a new segment starts on a speaker change,
a pause, or when a segment grows too long to read comfortably.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from meetings.asr.base import AsrResult, AsrWord
from meetings.audio.chunker import ChunkPlan
from meetings.text.normalize import detect_language

PAUSE_SPLIT_MS = 1500
MAX_SEGMENT_MS = 30_000


@dataclass(slots=True)
class PlacedWord:
    text: str
    start_ms: int
    end_ms: int
    chunk_seq: int
    speaker: str | None
    confidence: float | None
    kind: str


@dataclass(slots=True)
class SegmentDraft:
    start_ms: int
    end_ms: int
    text: str
    chunk_seq: int | None
    chunk_speaker: str | None
    language: str | None = None
    language_confidence: float | None = None
    asr_confidence: float | None = None
    is_gap: bool = False
    words: list[dict] = field(default_factory=list)


def place_words(plan: ChunkPlan, result: AsrResult) -> list[PlacedWord]:
    placed: list[PlacedWord] = []
    for word in result.words:
        start = plan.start_ms + word.start_ms
        end = plan.start_ms + max(word.end_ms, word.start_ms)
        mid = (start + end) // 2
        if not plan.core_start_ms <= mid < plan.core_end_ms:
            continue
        placed.append(_placed(word, start, end, plan.seq))
    return placed


def _placed(word: AsrWord, start: int, end: int, seq: int) -> PlacedWord:
    return PlacedWord(word.text, start, end, seq, word.speaker, word.confidence, word.kind)


def _flush(words: list[PlacedWord], chunk_language: str | None, lang_p: float | None):
    real = [w for w in words if w.kind == "word"]
    if not real:
        return None
    text = "".join(w.text if w.kind != "event" else "" for w in words).strip()
    text = " ".join(text.split())
    confidences = [w.confidence for w in real if w.confidence is not None]
    language = detect_language(text, fallback=chunk_language)
    return SegmentDraft(
        start_ms=real[0].start_ms,
        end_ms=real[-1].end_ms,
        text=text,
        chunk_seq=real[0].chunk_seq,
        chunk_speaker=real[0].speaker,
        language=language,
        language_confidence=lang_p if language == chunk_language else None,
        asr_confidence=sum(confidences) / len(confidences) if confidences else None,
        words=[{"w": w.text, "s": w.start_ms, "e": w.end_ms, "c": w.confidence} for w in real],
    )


def segment_chunk(
    plan: ChunkPlan, result: AsrResult, *, pause_ms: int = PAUSE_SPLIT_MS
) -> list[SegmentDraft]:
    placed = place_words(plan, result)
    segments: list[SegmentDraft] = []
    current: list[PlacedWord] = []
    last_word: PlacedWord | None = None
    for word in placed:
        if word.kind == "word" and last_word is not None:
            split = (
                word.speaker != last_word.speaker
                or word.start_ms - last_word.end_ms > pause_ms
                or word.end_ms - current[0].start_ms > MAX_SEGMENT_MS
            )
            if split:
                draft = _flush(current, result.language, result.language_probability)
                if draft:
                    segments.append(draft)
                current = []
        if word.kind == "spacing" and not current:
            continue
        current.append(word)
        if word.kind == "word":
            last_word = word
    draft = _flush(current, result.language, result.language_probability)
    if draft:
        segments.append(draft)
    return segments


def gap_segment(plan: ChunkPlan) -> SegmentDraft:
    return SegmentDraft(
        start_ms=plan.core_start_ms,
        end_ms=plan.core_end_ms,
        text="",
        chunk_seq=plan.seq,
        chunk_speaker=None,
        is_gap=True,
    )


def stitch(chunks: list[tuple[ChunkPlan, AsrResult | None]]) -> list[SegmentDraft]:
    segments: list[SegmentDraft] = []
    for plan, result in sorted(chunks, key=lambda item: item[0].seq):
        if result is None:
            segments.append(gap_segment(plan))
        else:
            segments.extend(segment_chunk(plan, result))
    return segments
