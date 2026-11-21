"""Name the AI's voice labels from the platform's speaker timeline (spec §5.3).

Pure functions. A *label key* is ``(chunk_seq, provider_label)`` — the AI's
"speaker_0" only means something inside one chunk. For each key we measure how
much of its speech overlaps each participant's highlighted intervals, after
shifting the highlights earlier by the UI lag (the highlight appears a moment
after someone starts talking).

A name is accepted only when one participant clearly dominates. Otherwise the
key stays unnamed: a wrong name is worse than no name.

Second check, when no one dominates: a tile lit most of the time (a noisy mic,
or two people in one room) overlaps every voice and says little. What counts
is how much *more* a participant is lit during this voice than during the
meeting's speech overall (the "lift"). Seen on a real call (2026-11-21): one
tile lit ~85% of all speech, another ~20% overall but 69% of one voice; that
voice is the second person, though the first overlaps it more.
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


LIFT_MIN_SHARE = 0.5  # the participant is lit during at least half of the voice
LIFT_MIN = 1.5  # ... clearly more than during the meeting's speech overall
LIFT_MIN_RATIO = 1.5  # ... and clearly more so than anyone else


def _covered(speech: list[Span], highlights: list[Span]) -> int:
    return sum(_overlap(s, h) for s in speech for h in highlights)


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

    all_speech = _merge([s for spans in label_spans.values() for s in spans])
    all_total = sum(end - start for start, end in all_speech)
    baseline = {
        pid: _covered(all_speech, hl) / all_total if all_total else 0.0
        for pid, hl in highlights.items()
    }

    matches: dict[LabelKey, LabelMatch] = {}
    for key, spans in label_spans.items():
        speech = _merge(spans)
        total = sum(end - start for start, end in speech)
        if total <= 0:
            matches[key] = LabelMatch(None, 0.0, 0.0, 0)
            continue
        share_of = {pid: _covered(speech, hl) / total for pid, hl in highlights.items()}
        shares = sorted(((s, pid) for pid, s in share_of.items()), reverse=True)
        best_share, best_pid = shares[0] if shares else (0.0, None)
        second = shares[1][0] if len(shares) > 1 else 0.0
        margin = best_share - second
        if best_pid is not None and best_share >= min_share and margin >= min_margin:
            matches[key] = LabelMatch(best_pid, best_share, margin, total)
            continue
        lifted = _by_lift(share_of, baseline)
        if lifted is not None:
            matches[key] = LabelMatch(lifted, share_of[lifted], margin, total)
        else:
            matches[key] = LabelMatch(None, best_share, margin, total)
    return matches


def _by_lift(share_of: dict[int, float], baseline: dict[int, float]) -> int | None:
    lifts = sorted(
        ((share_of[pid] / baseline[pid], pid) for pid in share_of if baseline.get(pid)),
        reverse=True,
    )
    if not lifts:
        return None
    best_lift, pid = lifts[0]
    second_lift = lifts[1][0] if len(lifts) > 1 else 0.0
    if (
        share_of[pid] >= LIFT_MIN_SHARE
        and best_lift >= LIFT_MIN
        and best_lift >= LIFT_MIN_RATIO * second_lift
    ):
        return pid
    return None
