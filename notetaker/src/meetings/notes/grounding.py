"""Second pass: drop notes items their cited lines don't support (spec §6.1).

A cheaper model reads each decision / action item / open question next to the
exact lines it cites and answers one question: do these lines support it? An
unsupported item is removed and logged in ``dropped_items`` with the reason, so
a reviewer can see what was taken out and why. If the check itself fails, the
notes are kept and marked unchecked — the pass can only remove, never add.
"""

from __future__ import annotations

import logging

from meetings.notes.generate import Line, render
from meetings.notes.llm import NotesBackend, NotesUnavailable

logger = logging.getLogger(__name__)

GROUNDING_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "supported": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["index", "supported", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["verdicts"],
    "additionalProperties": False,
}

SYSTEM = """\
You check meeting notes against a transcript. For each numbered item you get the \
item and the transcript lines it cites. Answer supported=true only if those lines \
actually say it (paraphrase and translation between Persian, Arabic and English \
are fine). Invented owners, dates, numbers or decisions are not supported. \
Give a one-sentence reason."""

_KINDS = (("decisions", "text"), ("action_items", "task"), ("open_questions", "text"))


def ground(
    content: dict, lines: list[Line], backend: NotesBackend, *, model: str
) -> tuple[dict, list[dict], int, int, bool]:
    """Returns (content, dropped, input_tokens, output_tokens, checked)."""
    by_id = {line.id: line for line in lines}
    items: list[tuple[str, dict]] = [
        (kind, item) for kind, _field in _KINDS for item in content.get(kind, [])
    ]
    if not items:
        return content, [], 0, 0, True

    blocks = []
    for index, (kind, item) in enumerate(items):
        field = dict(_KINDS)[kind]
        cited = [by_id[i] for i in item.get("segment_ids", []) if i in by_id]
        extra = ""
        if kind == "action_items":
            extra = f" (owner: {item.get('owner') or 'none'}; due: {item.get('due') or 'none'})"
        blocks.append(
            f"ITEM {index} [{kind}]: {item.get(field, '')}{extra}\nLINES:\n{render(cited)}"
        )

    try:
        reply = backend.complete(
            model=model,
            system=SYSTEM,
            prompt="\n\n".join(blocks),
            schema=GROUNDING_SCHEMA,
            max_tokens=4000,
            effort="low",
        )
    except NotesUnavailable as exc:
        logger.warning("grounding check unavailable, notes kept unchecked: %s", exc)
        return content, [], 0, 0, False

    unsupported = {
        v["index"]: v.get("reason", "")
        for v in reply.data.get("verdicts", [])
        if not v.get("supported", True)
    }
    dropped = [
        {"kind": kind, "item": item, "reason": f"not supported by cited lines: {unsupported[i]}"}
        for i, (kind, item) in enumerate(items)
        if i in unsupported
    ]
    removed = {id(item) for i, (_kind, item) in enumerate(items) if i in unsupported}
    for kind, _field in _KINDS:
        content[kind] = [item for item in content.get(kind, []) if id(item) not in removed]
    return content, dropped, reply.input_tokens, reply.output_tokens, True
