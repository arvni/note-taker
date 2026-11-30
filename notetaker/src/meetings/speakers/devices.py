"""Who spoke from which device, from the per-stream level log (``bot/streams.py``).

Why: tile highlights follow the *sound* each device sends, so a mic that picks
up the call's own audio lights its tile while someone else talks (seen on a
real call, 2026-11-21). The level log names the *source* of each packet: Meet
tags forwarded audio with the sending device's id (RTP contributing source,
CSRC; the SSRC when there is no CSRC). The loudest source at a moment is the
device whose speaker is talking; an echo on another device is quieter.

No audio is analysed here: the levels are the numbers Meet itself put in the
packets, read back from the log. Pure functions:

* :func:`device_spans` - per source, when it was the loudest one;
* :func:`map_devices` - which participant each source belongs to, by how its
  speech lines up with the tile highlights over the *whole* call (one call-long
  match is much steadier than one per sentence);
* :func:`device_timeline` - the mapped spans as a speaker timeline, used in
  place of the tile highlights.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

from meetings.speakers.match import Span, TimelineSpan, _merge, _overlap

SAMPLE_MS = 250  # the recorder samples levels every 250 ms


def read_levels(path: Path) -> list[dict]:
    """The ``levels`` rows of a ``streams.jsonl``; [] when missing or unreadable."""
    rows: list[dict] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a line cut short by a crash
        if isinstance(row, dict) and row.get("type") == "levels":
            rows.append(row)
    return rows


def _sources(rows: list[dict]) -> dict[str, float]:
    """Level per source at one sample. A track with CSRCs is a forwarding slot:
    its CSRCs name the devices; otherwise its SSRC is the device."""
    by_track: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_track[str(row.get("id"))].append(row)
    levels: dict[str, float] = {}
    for track_rows in by_track.values():
        csrc = [r for r in track_rows if r.get("kind") == "csrc"]
        for r in csrc or [r for r in track_rows if r.get("kind") == "ssrc"]:
            level = r.get("level")
            if isinstance(level, int | float) and r.get("source") is not None:
                key = f"{r['kind']}:{r['source']}"
                levels[key] = max(levels.get(key, 0.0), float(level))
    return levels


def device_spans(
    samples: Iterable[dict], *, min_level: float = 0.01, gap_ms: int = 500
) -> dict[str, list[Span]]:
    """Per source, the spans in which it was the loudest source above ``min_level``."""
    raw: dict[str, list[Span]] = defaultdict(list)
    for sample in samples:
        levels = _sources(sample.get("rows") or [])
        if not levels:
            continue
        source, level = max(levels.items(), key=lambda kv: kv[1])
        if level >= min_level:
            t = int(sample.get("t_ms", 0))
            raw[source].append((t, t + SAMPLE_MS))
    spans: dict[str, list[Span]] = {}
    for source, items in raw.items():
        bridged = [(s, e + gap_ms) for s, e in items]  # short pauses stay one turn
        spans[source] = [(s, e - gap_ms) for s, e in _merge(bridged)]
    return spans


def map_devices(
    spans: dict[str, list[Span]],
    tiles: list[TimelineSpan],
    *,
    lag_ms: int,
    min_share: float,
    min_margin: float,
    min_speech_ms: int = 3000,
) -> dict[str, int]:
    """Source -> participant id, only where one participant's tile clearly dominates.

    Echo lights a second tile while someone talks, so a plain "best tile wins
    by a margin" test fails exactly when it matters. Instead the clearest pairs
    are taken first and each participant once: the talker's own tile is lit
    for all of their speech, the echoing tile only for part of it. The margin is
    then measured against the participants still free. Sources left over (the
    same person reconnecting gets a new source) fall back to the plain test.
    """
    by_pid: dict[int, list[Span]] = defaultdict(list)
    for t in tiles:
        by_pid[t.participant_id].append((t.start_ms - lag_ms, t.end_ms - lag_ms))
    lit = {pid: _merge(s) for pid, s in by_pid.items()}

    shares: dict[str, dict[int, float]] = {}
    for source, items in spans.items():
        speech = _merge(items)
        total = sum(e - s for s, e in speech)
        if total < min_speech_ms:
            continue
        shares[source] = {
            pid: sum(_overlap(a, b) for a in speech for b in hl) / total for pid, hl in lit.items()
        }

    def clear_winner(row: dict[int, float], free: set[int]) -> int | None:
        ranked = sorted(((row[p], p) for p in free), reverse=True)
        if not ranked or ranked[0][0] < min_share:
            return None
        second = ranked[1][0] if len(ranked) > 1 else 0.0
        return ranked[0][1] if ranked[0][0] - second >= min_margin else None

    owners: dict[str, int] = {}
    free = set(lit)
    pairs = sorted(
        ((share, source, pid) for source, row in shares.items() for pid, share in row.items()),
        reverse=True,
    )
    changed = True
    while changed:  # taking one pair can make another clear: repeat until none is
        changed = False
        for _share, source, pid in pairs:
            if source in owners or pid not in free:
                continue
            if clear_winner(shares[source], free) == pid:
                owners[source] = pid
                free.discard(pid)
                changed = True
                break
    for source, row in shares.items():  # a reconnect: same person, new source
        if source not in owners and (pid := clear_winner(row, set(lit))) is not None:
            owners[source] = pid
    return owners


def device_timeline(spans: dict[str, list[Span]], owners: dict[str, int]) -> list[TimelineSpan]:
    return [
        TimelineSpan(owners[source], start, end)
        for source, items in spans.items()
        if source in owners
        for start, end in items
    ]
