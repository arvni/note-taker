"""Name the AI's voice labels from the platform's speaker timeline (spec §5.3).

Pure functions. A *label key* is ``(chunk_seq, provider_label)`` — the AI's
"speaker_0" only means something inside one chunk. For each key we measure how
much of its speech overlaps each participant's highlighted intervals, after
shifting the highlights earlier by the UI lag (the highlight appears a moment
after someone starts talking).

A name is accepted only when one participant clearly dominates. Otherwise the
key stays unnamed: a wrong name is worse than no name.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

LabelKey = tuple[int, str]
Span = tuple[int, int]


@dataclass(frozen=True, slots=True)
class TimelineSpan:
    participant_id: int
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class LabelMatch:
    participant_id: int | None
    share: float  # best participant's share of this label's speech
    margin: float  # best minus second-best share
    speech_ms: int


def _overlap(a: Span, b: Span) -> int:
    return max(0, min(a[1], b[1]) - max(a[0], b[0]))


def _merge(spans: list[Span]) -> list[Span]:
    merged: list[Span] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def match_labels(
    label_spans: dict[LabelKey, list[Span]],
    timeline: list[TimelineSpan],
    *,
    lag_ms: int = 600,
    min_share: float = 0.6,
    min_margin: float = 0.2,
) -> dict[LabelKey, LabelMatch]:
    by_participant: dict[int, list[Span]] = defaultdict(list)
    for span in timeline:
        by_participant[span.participant_id].append((span.start_ms - lag_ms, span.end_ms - lag_ms))
    highlights = {pid: _merge(spans) for pid, spans in by_participant.items()}

    matches: dict[LabelKey, LabelMatch] = {}
    for key, spans in label_spans.items():
        speech = _merge(spans)
        total = sum(end - start for start, end in speech)
        if total <= 0:
            matches[key] = LabelMatch(None, 0.0, 0.0, 0)
            continue
        shares = sorted(
            (
                (sum(_overlap(s, h) for s in speech for h in hl) / total, pid)
                for pid, hl in highlights.items()
            ),
            reverse=True,
        )
        best_share, best_pid = shares[0] if shares else (0.0, None)
        second = shares[1][0] if len(shares) > 1 else 0.0
        margin = best_share - second
        accepted = best_pid is not None and best_share >= min_share and margin >= min_margin
        matches[key] = LabelMatch(best_pid if accepted else None, best_share, margin, total)
    return matches
