"""PII redaction for anything that leaves the process.

Open question 5 in the plan: email and WhatsApp traffic in a clinical lab
carries patient-identifiable data, and the LLM judge is the one component that
may send message text to a third party. This module is the boundary.

The design accepts a real trade-off. Redaction is pattern-based, so it is not a
guarantee — free-text prose ("Mrs Khouri's daughter came in Tuesday") survives
it. It removes the *structured* identifiers that make a leak linkable at scale
(addresses, phone numbers, MRNs, national IDs), which is what makes an external
judge defensible for a pilot. It is not a substitute for a self-hosted model if
the lab's data-handling rules forbid egress outright — hence
``policy.llm.redact_pii`` and the ``openai_compatible`` provider pointing at a
local endpoint.

Placeholders are *stable within a single call*: the same phone number becomes
``[PHONE_1]`` everywhere in that message, so the judge can still follow "I
called that number" without ever seeing it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Order matters: emails before phones, because an address can contain digits
# that a loose phone pattern would otherwise chew into.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("URL", re.compile(r"https?://\S+")),
    # Emirates ID and similar 15-digit national identifiers, dashed or not.
    ("NATIONAL_ID", re.compile(r"\b\d{3}-\d{4}-\d{7}-\d{1}\b")),
    # International or local phone numbers, 7+ digits with optional separators.
    # The trailing guard blocks a following word character, slash or dash, and a
    # period *only when a digit follows it* — so "192.168.1.1" and "v1.2-rc" are
    # left alone, while a number ending a sentence ("...call 050 123 4567.") is
    # still matched in full. Blocking every "." truncated the last group and
    # leaked it into the prompt.
    ("PHONE", re.compile(r"(?<![\w./-])\+?\d[\d\s().-]{6,17}\d(?![\w/-]|\.\d)")),
    # Medical record / patient numbers, e.g. MRN 88213 or PID-4471.
    ("MRN", re.compile(r"\b(?:MRN|PID|patient\s*(?:id|no|number))[\s:#-]*([A-Z0-9-]{3,})\b", re.I)),
    ("DOB", re.compile(r"\b(?:19|20)\d{2}[-/]\d{1,2}[-/]\d{1,2}\b")),
)

# Identifiers the pipeline needs the judge to see: an order or invoice number is
# the subject of the factual claim being assessed, and blanking it makes the
# assessment meaningless. They are business references, not personal ones.
_PRESERVE = re.compile(r"\b(?:INV|ORD|ORDER|LAB|SO|REF)[-/ ]?\d{3,}\b|\b[A-Z]{2,4}-\d{4,}\b", re.I)
_PRESERVE_TOKEN = "\x00PRESERVE{}\x00"


@dataclass(slots=True)
class Redaction:
    """Redacted text plus the mapping needed to read a judge's output back.

    The map stays in this process. It is never persisted with the score — the
    stored justification refers to ``[PHONE_1]`` and that is deliberate.
    """

    text: str
    mapping: dict[str, str]

    @property
    def count(self) -> int:
        return len(self.mapping)


def redact(text: str | None) -> Redaction:
    """Replace structured identifiers with stable placeholders."""
    if not text:
        return Redaction("", {})

    # Park business references so the identifier patterns cannot eat them.
    preserved: list[str] = []

    def _park(match: re.Match[str]) -> str:
        preserved.append(match.group(0))
        return _PRESERVE_TOKEN.format(len(preserved) - 1)

    working = _PRESERVE.sub(_park, text)

    mapping: dict[str, str] = {}
    seen: dict[str, str] = {}
    counters: dict[str, int] = {}

    for label, pattern in _PATTERNS:

        def _replace(match: re.Match[str], label: str = label) -> str:
            original = match.group(0)
            if original in seen:
                return seen[original]
            counters[label] = counters.get(label, 0) + 1
            placeholder = f"[{label}_{counters[label]}]"
            seen[original] = placeholder
            mapping[placeholder] = original
            return placeholder

        working = pattern.sub(_replace, working)

    for index, original in enumerate(preserved):
        working = working.replace(_PRESERVE_TOKEN.format(index), original)

    return Redaction(working, mapping)


def redact_text(text: str | None) -> str:
    """``redact`` when only the string is wanted."""
    return redact(text).text
