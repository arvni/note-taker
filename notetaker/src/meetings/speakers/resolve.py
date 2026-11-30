"""Turn per-chunk label matches and cross-chunk links into meeting-wide speakers.

Pure function. Output labels are deterministic (``P<participant id>``,
``P<id>.<n>`` for several voices on one device, ``U<n>`` for unresolved voices
in order of first appearance), so a manual rename keyed on the label survives a
re-run of this stage.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from meetings.speakers.link import UnionFind
from meetings.speakers.match import LabelKey, LabelMatch

ROOM_MIN_SPEECH_MS = 15_000


@dataclass(frozen=True, slots=True)
class TrackSpec:
    label: str
    display_name: str
    participant_id: int | None
    method: str  # platform | device | overlap_link | none
    confidence: float | None


def resolve_tracks(
    keys_in_order: list[LabelKey],
    matches: dict[LabelKey, LabelMatch],
    links: list[tuple[LabelKey, LabelKey]],
    participant_names: dict[int, str],
    *,
    has_timeline: bool,
    named_method: str = "platform",
    room_min_speech_ms: int = ROOM_MIN_SPEECH_MS,
) -> dict[LabelKey, TrackSpec]:
    uf = UnionFind()
    for key in keys_in_order:
        uf.find(key)
    for a, b in links:
        uf.union(a, b)

    def own_pid(key: LabelKey) -> int | None:
        match = matches.get(key)
        return match.participant_id if match else None

    # Several distinct voices named after one participant in the same chunk:
    # one device shared by several people (a meeting room).
    room_keys: set[LabelKey] = set()
    by_chunk_pid: dict[tuple[int, int], list[LabelKey]] = defaultdict(list)
    for key in keys_in_order:
        pid = own_pid(key)
        if pid is not None and matches[key].speech_ms >= room_min_speech_ms:
            by_chunk_pid[(key[0], pid)].append(key)
    for keys in by_chunk_pid.values():
        if len({uf.find(k) for k in keys}) >= 2:
            room_keys.update(keys)

    groups: dict[LabelKey, list[LabelKey]] = defaultdict(list)
    for key in keys_in_order:
        groups[uf.find(key)].append(key)

    result: dict[LabelKey, TrackSpec] = {}
    room_numbers: dict[int, dict[LabelKey, int]] = defaultdict(dict)
    unknown_numbers: dict[LabelKey, int] = {}
    unknown_word = "Unknown speaker" if has_timeline else "Speaker"

    for key in keys_in_order:
        root = uf.find(key)
        members = groups[root]
        named = {own_pid(k) for k in members} - {None}
        pid = own_pid(key)

        if pid is not None and (key in room_keys or any(k in room_keys for k in members)):
            numbers = room_numbers[pid]
            number = numbers.setdefault(root, len(numbers) + 1)
            name = participant_names.get(pid, f"Participant {pid}")
            result[key] = TrackSpec(
                f"P{pid}.{number}", f"{name} · Speaker {number}", pid, named_method, None
            )
            continue

        if pid is None and len(named) == 1:
            pid = next(iter(named))
            method = "overlap_link"
        else:
            method = named_method

        if pid is not None:
            shares = [matches[k] for k in members if own_pid(k) == pid]
            total = sum(m.speech_ms for m in shares) or 1
            confidence = sum(m.share * m.speech_ms for m in shares) / total
            result[key] = TrackSpec(
                f"P{pid}",
                participant_names.get(pid, f"Participant {pid}"),
                pid,
                method,
                round(confidence, 3),
            )
            continue

        number = unknown_numbers.setdefault(root, len(unknown_numbers) + 1)
        spans_chunks = len({k[0] for k in members}) > 1
        result[key] = TrackSpec(
            f"U{number}",
            f"{unknown_word} {number}",
            None,
            "overlap_link" if spans_chunks else "none",
            None,
        )
    return result
