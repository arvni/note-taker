"""Speaker stage: read segments + timeline, write ``SpeakerTrack`` rows (spec §5)."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from meetings.config import MeetingsPolicy
from meetings.models import Chunk, Meeting, Participant, Segment, SpeakerTimelineEntry, SpeakerTrack
from meetings.speakers.devices import device_spans, device_timeline, map_devices, read_levels
from meetings.speakers.link import OverlapWord, link_across_chunks
from meetings.speakers.match import LabelKey, TimelineSpan, match_labels
from meetings.speakers.resolve import resolve_tracks

NO_LABEL = "?"


def _key(segment: Segment) -> LabelKey:
    return (segment.chunk_seq or 0, segment.chunk_speaker or NO_LABEL)


def _device_timeline(
    streams_log: Path | None, tiles: list[TimelineSpan], policy: MeetingsPolicy
) -> list[TimelineSpan]:
    """Speech per device, named via the tiles; [] when that is not possible."""
    if streams_log is None or not tiles:
        return []
    sp = policy.speakers
    spans = device_spans(read_levels(streams_log), min_level=sp.stream_min_level)
    owners = map_devices(
        spans,
        tiles,
        lag_ms=sp.ui_speaker_lag_ms - sp.stream_lag_ms,
        min_share=sp.min_overlap_share,
        min_margin=sp.min_margin,
    )
    return device_timeline(spans, owners)


def assign_speakers(
    session: Session,
    meeting: Meeting,
    policy: MeetingsPolicy,
    *,
    streams_log: Path | None = None,
) -> int:
    """(Re)build speaker tracks. Manual renames are kept by track label.

    With ``speakers.source: streams`` and a level log from the bot, voices are
    matched to *devices* (see ``devices.py``); otherwise to tile highlights.
    """
    manual = {
        t.label: t.display_name
        for t in session.scalars(
            select(SpeakerTrack).where(
                SpeakerTrack.meeting_id == meeting.id, SpeakerTrack.method == "manual"
            )
        )
    }
    segments = [
        s
        for s in session.scalars(
            select(Segment).where(Segment.meeting_id == meeting.id).order_by(Segment.start_ms)
        )
        if not s.is_gap
    ]
    for segment in session.scalars(select(Segment).where(Segment.meeting_id == meeting.id)):
        segment.speaker_track_id = None
    session.execute(delete(SpeakerTrack).where(SpeakerTrack.meeting_id == meeting.id))
    session.flush()
    if not segments:
        return 0

    keys_in_order: list[LabelKey] = []
    label_spans: dict[LabelKey, list[tuple[int, int]]] = defaultdict(list)
    for segment in segments:
        key = _key(segment)
        if key not in label_spans:
            keys_in_order.append(key)
        words = segment.words or [{"s": segment.start_ms, "e": segment.end_ms}]
        label_spans[key].extend((w["s"], w["e"]) for w in words)

    timeline = [
        TimelineSpan(e.participant_id, e.start_ms, e.end_ms)
        for e in session.scalars(
            select(SpeakerTimelineEntry).where(SpeakerTimelineEntry.meeting_id == meeting.id)
        )
    ]
    source = policy.speakers.source
    devices = _device_timeline(streams_log, timeline, policy) if source == "streams" else []
    use_timeline = source != "none" and bool(timeline)
    if devices:
        timeline, lag_ms, named_method = devices, policy.speakers.stream_lag_ms, "device"
    else:
        lag_ms, named_method = policy.speakers.ui_speaker_lag_ms, "platform"
    matches = match_labels(
        label_spans,
        timeline if use_timeline else [],
        lag_ms=lag_ms,
        min_share=policy.speakers.min_overlap_share,
        min_margin=policy.speakers.min_margin,
    )

    chunks = list(
        session.scalars(select(Chunk).where(Chunk.meeting_id == meeting.id).order_by(Chunk.seq))
    )
    words_by_chunk: dict[int, list[OverlapWord]] = defaultdict(list)
    overlaps: dict[int, tuple[int, int]] = {}
    for chunk, nxt in zip(chunks, chunks[1:], strict=False):
        if nxt.start_ms < chunk.end_ms:
            overlaps[chunk.seq] = (nxt.start_ms, chunk.end_ms)
    for chunk in chunks:
        if chunk.status != "done" or not chunk.result:
            continue
        for word in chunk.result.get("words", []):
            if word.get("kind", "word") != "word":
                continue
            words_by_chunk[chunk.seq].append(
                OverlapWord(
                    key=(chunk.seq, word.get("speaker") or NO_LABEL),
                    text=word.get("text", ""),
                    start_ms=chunk.start_ms + int(word.get("start_ms", 0)),
                )
            )
    links = link_across_chunks(words_by_chunk, overlaps)

    names = {
        p.id: p.display_name
        for p in session.scalars(select(Participant).where(Participant.meeting_id == meeting.id))
    }
    specs = resolve_tracks(
        keys_in_order, matches, links, names, has_timeline=use_timeline, named_method=named_method
    )

    tracks: dict[str, SpeakerTrack] = {}
    for spec in specs.values():
        if spec.label in tracks:
            continue
        track = SpeakerTrack(
            meeting_id=meeting.id,
            label=spec.label,
            display_name=manual.get(spec.label, spec.display_name),
            participant_id=spec.participant_id,
            method="manual" if spec.label in manual else spec.method,
            confidence=spec.confidence,
        )
        session.add(track)
        tracks[spec.label] = track
    session.flush()
    for segment in segments:
        segment.speaker_track_id = tracks[specs[_key(segment)].label].id
    return len(tracks)


def rename_speaker(session: Session, meeting: Meeting, label: str, new_name: str) -> SpeakerTrack:
    """Rename one speaker across the whole meeting (spec §5.7)."""
    new_name = " ".join(new_name.split())
    if not new_name:
        raise ValueError("name must not be empty")
    track = session.scalar(
        select(SpeakerTrack).where(
            SpeakerTrack.meeting_id == meeting.id, SpeakerTrack.label == label
        )
    )
    if track is None:
        raise LookupError(f"no speaker {label!r} in this meeting")
    track.display_name = new_name[:300]
    track.method = "manual"
    session.flush()
    return track
