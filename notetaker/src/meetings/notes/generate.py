"""AI notes from a transcript (spec §6.1).

The transcript is rendered as numbered lines (``[12] 00:05:31 Ahmed (fa): …``),
and every decision, action item and open question must cite the line numbers it
came from. Those citations are what the grounding pass (:mod:`grounding`)
checks, and what the transcript view links to.

Rules enforced in code, not just in the prompt:

* an owner must be one of the meeting's named speakers, otherwise "unassigned";
* an item citing only low-confidence Arabic lines, or lines that don't exist,
  is dropped (spec §4.4.1);
* identifiers are redacted before the transcript leaves the process and put
  back into the notes afterwards (the notes go only to people who were there).
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field

from common.redact import redact
from meetings.config import MeetingsPolicy
from meetings.notes.llm import NotesBackend, NotesUnavailable

PROMPT_VERSION = "n1"
LANGUAGE_NAMES = {
    "en": "English",
    "fa": "Persian (Farsi)",
    "ar": "Modern Standard Arabic",
}

_ITEM_WITH_SOURCES = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "segment_ids": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["text", "segment_ids"],
    "additionalProperties": False,
}

NOTES_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "overview": {"type": "string", "description": "3-5 sentences."},
        "chapters": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "start_segment_id": {"type": "integer"},
                    "summary": {"type": "string"},
                },
                "required": ["title", "start_segment_id", "summary"],
                "additionalProperties": False,
            },
        },
        "decisions": {"type": "array", "items": _ITEM_WITH_SOURCES},
        "action_items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "owner": {
                        "type": "string",
                        "description": "Exactly one speaker name from the list, or empty.",
                    },
                    "due": {
                        "type": "string",
                        "description": "Only if a date or deadline was said aloud, else empty.",
                    },
                    "segment_ids": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["task", "owner", "due", "segment_ids"],
                "additionalProperties": False,
            },
        },
        "open_questions": {"type": "array", "items": _ITEM_WITH_SOURCES},
    },
    "required": ["overview", "chapters", "decisions", "action_items", "open_questions"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """\
You write meeting notes for a clinical diagnostics laboratory. You receive a \
transcript as numbered lines: [line] time speaker (language): text. Speakers \
switch between Persian, Gulf Arabic and English, sometimes mid-sentence.

Write only what the transcript supports. Never invent decisions, owners, dates \
or numbers. If something was discussed but not decided, it is an open question, \
not a decision.

Every decision, action item and open question must list the line numbers that \
support it in segment_ids. An action item's owner must be exactly one of the \
listed speaker names, or empty when no one clearly took it on. Set due only when \
a date or deadline was actually said. Lines marked LOW-CONFIDENCE may be \
misheard: do not base an item on them alone.

Placeholders such as [PHONE_1] stand for redacted values; keep them unchanged.
Write all notes in {language}."""


@dataclass(slots=True)
class Line:
    id: int  # segment id
    start_ms: int
    speaker: str
    language: str | None
    text: str
    low_confidence: bool = False


@dataclass(slots=True)
class NotesResult:
    content: dict
    dropped: list[dict] = field(default_factory=list)
    model: str = ""
    language: str = "en"
    input_tokens: int = 0
    output_tokens: int = 0


def _clock(ms: int) -> str:
    s = ms // 1000
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def render(lines: list[Line]) -> str:
    out = []
    for line in lines:
        flag = " LOW-CONFIDENCE" if line.low_confidence else ""
        lang = line.language or "?"
        out.append(
            f"[{line.id}] {_clock(line.start_ms)} {line.speaker} ({lang}){flag}: {line.text}"
        )
    return "\n".join(out)


def _windows(lines: list[Line], max_chars: int) -> list[list[Line]]:
    windows: list[list[Line]] = [[]]
    size = 0
    for line in lines:
        length = len(line.text) + 40
        if windows[-1] and size + length > max_chars:
            windows.append([])
            size = 0
        windows[-1].append(line)
        size += length
    return windows


def _unredact(value, mapping: dict[str, str]):
    if isinstance(value, str):
        for placeholder, original in mapping.items():
            value = value.replace(placeholder, original)
        return value
    if isinstance(value, list):
        return [_unredact(v, mapping) for v in value]
    if isinstance(value, dict):
        return {k: _unredact(v, mapping) for k, v in value.items()}
    return value


def validate(content: dict, lines: list[Line]) -> tuple[dict, list[dict]]:
    """Code-level rules the model cannot be trusted to follow alone."""
    by_id = {line.id: line for line in lines}
    speakers = {line.speaker for line in lines}
    dropped: list[dict] = []

    def keep(kind: str, item: dict) -> bool:
        cited = [i for i in item.get("segment_ids", []) if i in by_id]
        if not cited:
            dropped.append({"kind": kind, "item": item, "reason": "cites no existing line"})
            return False
        if all(by_id[i].low_confidence for i in cited):
            dropped.append(
                {"kind": kind, "item": item, "reason": "only low-confidence lines as source"}
            )
            return False
        item["segment_ids"] = cited
        return True

    content["decisions"] = [d for d in content.get("decisions", []) if keep("decision", d)]
    content["open_questions"] = [
        q for q in content.get("open_questions", []) if keep("open_question", q)
    ]
    actions = []
    for item in content.get("action_items", []):
        if not keep("action_item", item):
            continue
        if item.get("owner") not in speakers:
            item["owner"] = ""
        actions.append(item)
    content["action_items"] = actions
    content["chapters"] = [
        c for c in content.get("chapters", []) if c.get("start_segment_id") in by_id
    ]
    return content, dropped


def talk_time(lines: list[Line], durations: dict[int, int]) -> list[dict]:
    totals: dict[str, int] = defaultdict(int)
    for line in lines:
        totals[line.speaker] += durations.get(line.id, 0)
    grand = sum(totals.values()) or 1
    return [
        {"speaker": name, "seconds": ms // 1000, "percent": round(100 * ms / grand, 1)}
        for name, ms in sorted(totals.items(), key=lambda kv: -kv[1])
    ]


def generate_notes(
    lines: list[Line],
    backend: NotesBackend,
    policy: MeetingsPolicy,
    *,
    language: str,
) -> NotesResult:
    if not lines:
        raise NotesUnavailable("transcript is empty")
    llm = policy.llm
    language_name = LANGUAGE_NAMES.get(language, "English")
    system = SYSTEM_PROMPT.format(language=language_name)
    speakers = sorted({line.speaker for line in lines})

    mapping: dict[str, str] = {}
    if llm.redact_pii:
        # One pass over the whole transcript keeps placeholders stable across lines.
        joined = redact("\n".join(line.text for line in lines))
        mapping = joined.mapping
        texts = joined.text.split("\n")
        lines = [
            Line(ln.id, ln.start_ms, ln.speaker, ln.language, texts[i], ln.low_confidence)
            for i, ln in enumerate(lines)
        ]

    def ask(prompt: str, model: str = llm.model) -> tuple[dict, str, int, int]:
        reply = backend.complete(
            model=model,
            system=system,
            prompt=prompt,
            schema=NOTES_SCHEMA,
            max_tokens=llm.max_output_tokens,
            effort=llm.effort,
        )
        return reply.data, reply.model, reply.input_tokens, reply.output_tokens

    header = "Speakers: " + ", ".join(speakers) + "\n\nTranscript:\n"
    windows = _windows(lines, llm.map_reduce_chars)
    tokens_in = tokens_out = 0
    if len(windows) == 1:
        content, model, i, o = ask(header + render(lines))
        tokens_in, tokens_out = i, o
    else:
        partials = []
        for n, window in enumerate(windows, 1):
            part, model, i, o = ask(
                f"This is part {n} of {len(windows)} of one meeting.\n\n{header}{render(window)}"
            )
            partials.append(part)
            tokens_in, tokens_out = tokens_in + i, tokens_out + o
        content, model, i, o = ask(
            "Merge these partial notes of ONE meeting into a single set of notes. Keep every "
            "item's segment_ids; merge duplicates; write one overview for the whole meeting."
            f"\nSpeakers: {', '.join(speakers)}\n\n" + json.dumps(partials, ensure_ascii=False)
        )
        tokens_in, tokens_out = tokens_in + i, tokens_out + o

    content = _unredact(content, mapping)
    content, dropped = validate(content, lines)
    return NotesResult(
        content=content,
        dropped=dropped,
        model=model,
        language=language,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
    )
