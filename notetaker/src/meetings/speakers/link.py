"""Link the same voice across chunks via the shared overlap (spec §5.3).

Neighbouring chunks both contain the 10 s around each cut. If label ``A`` in
chunk *n* and label ``B`` in chunk *n+1* both produced the same words at the
same meeting time inside that overlap, they are the same voice. Pure function.
"""

from __future__ import annotations

from dataclasses import dataclass

from meetings.speakers.match import LabelKey

TIME_TOLERANCE_MS = 400
MIN_SHARED_WORDS = 2


@dataclass(frozen=True, slots=True)
class OverlapWord:
    key: LabelKey
    text: str
    start_ms: int  # meeting clock


def _norm(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalnum())


def link_across_chunks(
    words_by_chunk: dict[int, list[OverlapWord]],
    overlaps: dict[int, tuple[int, int]],
) -> list[tuple[LabelKey, LabelKey]]:
    """Return pairs of keys judged to be the same voice.

    ``overlaps[n]`` is the meeting-time range shared by chunk ``n`` and ``n+1``.
    """
    links: list[tuple[LabelKey, LabelKey]] = []
    for seq, (lo, hi) in sorted(overlaps.items()):
        left = [w for w in words_by_chunk.get(seq, []) if lo <= w.start_ms < hi]
        right = [w for w in words_by_chunk.get(seq + 1, []) if lo <= w.start_ms < hi]
        votes: dict[tuple[LabelKey, LabelKey], int] = {}
        for a in left:
            for b in right:
                if (
                    abs(a.start_ms - b.start_ms) <= TIME_TOLERANCE_MS
                    and _norm(a.text)
                    and _norm(a.text) == _norm(b.text)
                ):
                    votes[(a.key, b.key)] = votes.get((a.key, b.key), 0) + 1
        # Each left label links to at most one right label: its strongest match.
        best_for_left: dict[LabelKey, tuple[int, LabelKey]] = {}
        for (a, b), count in votes.items():
            if count >= MIN_SHARED_WORDS and count > best_for_left.get(a, (0, a))[0]:
                best_for_left[a] = (count, b)
        links.extend((a, b) for a, (_count, b) in best_for_left.items())
    return links


class UnionFind:
    def __init__(self) -> None:
        self.parent: dict[LabelKey, LabelKey] = {}

    def find(self, key: LabelKey) -> LabelKey:
        self.parent.setdefault(key, key)
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def union(self, a: LabelKey, b: LabelKey) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)
