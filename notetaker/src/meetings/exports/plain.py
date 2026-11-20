"""Text exports: txt, md, srt, vtt, json, action_items.csv (spec §6.2)."""

from __future__ import annotations

import csv
import io
import json

from meetings.exports.bundle import ExportBundle, ExportSegment, clock

RLM = "‏"  # keeps "[time] name:" from flipping around RTL text in plain viewers


def _gap(seg: ExportSegment) -> str:
    return f"[{clock(seg.start_ms)}–{clock(seg.end_ms)} — not transcribed]"


def _line(seg: ExportSegment) -> str:
    if seg.is_gap:
        return _gap(seg)
    flag = " (?)" if seg.low_confidence else ""
    text = f"{RLM}{seg.text}" if seg.rtl else seg.text
    return f"[{clock(seg.start_ms)}] {seg.speaker}{flag}: {text}"


def _header(bundle: ExportBundle) -> list[str]:
    started = bundle.started_at.strftime("%Y-%m-%d %H:%M UTC") if bundle.started_at else ""
    return [
        bundle.title,
        f"{started} · {clock(bundle.duration_ms)} · {bundle.platform}",
        "Attendees: " + ", ".join(bundle.attendees),
    ]


def transcript_txt(bundle: ExportBundle) -> str:
    lines = [*_header(bundle), "", *(_line(s) for s in bundle.segments), "", bundle.consent_line]
    return "\n".join(lines) + "\n"


def transcript_md(bundle: ExportBundle) -> str:
    out = [f"# {bundle.title}", "", "  \n".join(_header(bundle)[1:]), "", "## Transcript", ""]
    for seg in bundle.segments:
        if seg.is_gap:
            out.append(f"*{_gap(seg)}*")
        else:
            flag = " *(low confidence)*" if seg.low_confidence else ""
            out.append(f"**[{clock(seg.start_ms)}] {seg.speaker}**{flag}: {seg.text}")
        out.append("")
    out.append(f"_{bundle.consent_line}_")
    return "\n".join(out) + "\n"


def _cue_time(ms: int, sep: str) -> str:
    return (
        f"{ms // 3_600_000:02d}:{ms // 60_000 % 60:02d}:{ms // 1000 % 60:02d}{sep}{ms % 1000:03d}"
    )


def transcript_srt(bundle: ExportBundle) -> str:
    cues = []
    n = 0
    for seg in bundle.segments:
        if seg.is_gap or not seg.text:
            continue
        n += 1
        cues.append(
            f"{n}\n{_cue_time(seg.start_ms, ',')} --> {_cue_time(seg.end_ms, ',')}\n"
            f"{seg.speaker}: {seg.text}\n"
        )
    return "\n".join(cues)


def transcript_vtt(bundle: ExportBundle) -> str:
    cues = ["WEBVTT", ""]
    for seg in bundle.segments:
        if seg.is_gap or not seg.text:
            continue
        speaker = seg.speaker.replace(">", "")
        cues.append(f"{_cue_time(seg.start_ms, '.')} --> {_cue_time(seg.end_ms, '.')}")
        cues.append(f"<v {speaker}>{seg.text}")
        cues.append("")
    return "\n".join(cues)


def transcript_json(bundle: ExportBundle) -> str:
    payload = {
        "meeting": {
            "id": bundle.uid,
            "title": bundle.title,
            "platform": bundle.platform,
            "started_at": bundle.started_at.isoformat() if bundle.started_at else None,
            "duration_ms": bundle.duration_ms,
            "language": bundle.language,
            "attendees": bundle.attendees,
            "consent": bundle.consent_line,
        },
        "segments": [
            {
                "id": s.id,
                "start_ms": s.start_ms,
                "end_ms": s.end_ms,
                "speaker": s.speaker,
                "language": s.language,
                "text": s.text,
                "gap": s.is_gap,
                "low_confidence": s.low_confidence,
                "translations": s.translations,
            }
            for s in bundle.segments
        ],
        "notes": bundle.notes,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def action_items_csv(bundle: ExportBundle) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["task", "owner", "due", "source_time"])
    starts = {s.id: s.start_ms for s in bundle.segments}
    for item in (bundle.notes or {}).get("action_items", []):
        cited = [starts[i] for i in item.get("segment_ids", []) if i in starts]
        writer.writerow(
            [
                item.get("task", ""),
                item.get("owner") or "unassigned",
                item.get("due", ""),
                clock(min(cited)) if cited else "",
            ]
        )
    # BOM so Excel opens Persian/Arabic as UTF-8 instead of mojibake.
    return "﻿" + buffer.getvalue()
