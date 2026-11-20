"""Plan where to cut a recording into chunks (spec §4.1).

Pure function: durations and silences in, a chunk plan out.

Each boundary is a **cut point** placed in the middle of the silence nearest to
the target length. Chunks then extend ``overlap/2`` past the cut on both sides,
so neighbouring chunks share ``overlap`` of audio centred on the cut. Each chunk
also carries its **core** range — from the previous cut to the next one. When
the results are stitched back together, a word is kept only from the chunk
whose core contains it. Because cuts sit in silences, that is the same as
"keep the copy farther from the chunk's edge", and no word is lost or doubled.
"""

from __future__ import annotations

from dataclasses import dataclass

from meetings.audio.ffmpeg import Silence


@dataclass(frozen=True, slots=True)
class ChunkPlan:
    seq: int
    start_ms: int  # audio sent to the AI starts here
    end_ms: int
    core_start_ms: int  # words are kept only if they fall in [core_start, core_end)
    core_end_ms: int


def plan_chunks(
    duration_ms: int,
    silences: list[Silence],
    *,
    target_ms: int = 300_000,
    overlap_ms: int = 10_000,
    search_window_ms: int = 45_000,
    min_tail_ms: int = 60_000,
) -> list[ChunkPlan]:
    if duration_ms <= 0:
        return []
    half = overlap_ms // 2
    by_mid = sorted(silences, key=lambda s: s.mid_ms)

    cuts: list[int] = []
    position = 0
    while duration_ms - position > target_ms + min_tail_ms:
        ideal = position + target_ms
        candidates = [
            s.mid_ms
            for s in by_mid
            if abs(s.mid_ms - ideal) <= search_window_ms and s.mid_ms - position > half * 4
        ]
        cut = min(candidates, key=lambda mid: abs(mid - ideal)) if candidates else ideal
        cuts.append(cut)
        position = cut

    bounds = [0, *cuts, duration_ms]
    plans: list[ChunkPlan] = []
    for seq, (core_start, core_end) in enumerate(zip(bounds, bounds[1:], strict=False)):
        plans.append(
            ChunkPlan(
                seq=seq,
                start_ms=max(0, core_start - half),
                end_ms=min(duration_ms, core_end + half),
                core_start_ms=core_start,
                core_end_ms=core_end,
            )
        )
    return plans
