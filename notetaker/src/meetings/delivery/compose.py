"""Build the emails. Pure: bundle + links + files in, ``EmailMessage`` out."""

from __future__ import annotations

import html
import mimetypes
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

from meetings.exports.bundle import ExportBundle, clock
from meetings.exports.docx_export import labels

RTL = {"fa", "ar"}


def _subject(bundle: ExportBundle) -> str:
    day = bundle.started_at.strftime("%Y-%m-%d") if bundle.started_at else ""
    return f"Meeting notes: {bundle.title}" + (f" ({day})" if day else "")


def _sections(bundle: ExportBundle) -> list[tuple[str, list[str]]]:
    notes = bundle.notes or {}
    t = labels(bundle.notes_language)
    starts = {s.id: s.start_ms for s in bundle.segments}

    def at(ids: list[int]) -> str:
        times = sorted(starts[i] for i in ids if i in starts)
        return f" [{clock(times[0])}]" if times else ""

    sections = [(t["overview"], [notes.get("overview", "")])]
    if notes.get("decisions"):
        sections.append(
            (t["decisions"], [d["text"] + at(d["segment_ids"]) for d in notes["decisions"]])
        )
    if notes.get("action_items"):
        rows = []
        for a in notes["action_items"]:
            due = f" · {t['due']}: {a['due']}" if a.get("due") else ""
            owner = a.get("owner") or t["unassigned"]
            rows.append(f"{a['task']} — {t['owner']}: {owner}{due}{at(a['segment_ids'])}")
        sections.append((t["actions"], rows))
    if notes.get("open_questions"):
        sections.append(
            (t["questions"], [q["text"] + at(q["segment_ids"]) for q in notes["open_questions"]])
        )
    return sections


def compose_notes_email(
    bundle: ExportBundle,
    *,
    sender: str,
    recipient: str,
    share_url: str | None,
    attachments: list[Path],
    omitted: list[str] | None = None,
) -> EmailMessage:
    sections = _sections(bundle)
    language = bundle.notes_language or "en"
    direction = "rtl" if language in RTL else "ltr"

    text = [bundle.title, ""]
    for i, (heading, rows) in enumerate(sections):
        text += [heading, *(rows if i == 0 else [f"- {r}" for r in rows]), ""]
    if share_url:
        text += [f"Transcript and recording: {share_url}", ""]
    if omitted:
        text += [f"Too large to attach (use the link): {', '.join(omitted)}", ""]
    text.append(bundle.consent_line)

    esc = html.escape
    body = [f'<div dir="{direction}" lang="{esc(language)}" style="font-family:sans-serif">']
    body.append(f"<h2>{esc(bundle.title)}</h2>")
    for i, (heading, rows) in enumerate(sections):
        body.append(f"<h3>{esc(heading)}</h3>")
        if i == 0:
            body.append(f"<p>{esc(rows[0])}</p>")
        else:
            body.append("<ul>" + "".join(f"<li>{esc(r)}</li>" for r in rows) + "</ul>")
    body.append("</div>")
    if share_url:
        body.append(f'<p><a href="{esc(share_url)}">Transcript and recording</a></p>')
    if omitted:
        body.append(f"<p>Too large to attach (use the link): {esc(', '.join(omitted))}</p>")
    body.append(f'<p style="color:#777;font-size:12px">{esc(bundle.consent_line)}</p>')

    message = EmailMessage()
    message["Subject"] = _subject(bundle)
    message["From"] = formataddr(("Meeting notetaker", sender))
    message["To"] = recipient
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    message["Auto-Submitted"] = "auto-generated"
    message.set_content("\n".join(text))
    message.add_alternative("\n".join(body), subtype="html")
    for path in attachments:
        ctype, _ = mimetypes.guess_type(path.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        message.add_attachment(
            path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name
        )
    return message


def compose_review_notice(
    title: str, *, sender: str, recipient: str, review_url: str
) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = f"Notes ready for review: {title}"
    message["From"] = formataddr(("Meeting notetaker", sender))
    message["To"] = recipient
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(
        f"The notes for “{title}” are ready.\n\n"
        f"Review speakers and notes, choose recipients and send: {review_url}\n\n"
        "Nothing has been sent to attendees yet."
    )
    return message


OUTCOME_TEXT = {
    "not_admitted": "The notetaker asked to join but was not admitted, so nothing was recorded.",
    "consent_declined": "Nobody allowed the recording, or someone declined; nothing was recorded.",
    "stopped_by_attendee": "An attendee stopped the recording; it was discarded per policy.",
    "failed": "The notetaker could not join the meeting.",
}


def compose_outcome_notice(
    title: str, outcome: str, reason: str, *, sender: str, recipient: str
) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = f"Notetaker: no notes for {title}"
    message["From"] = formataddr(("Meeting notetaker", sender))
    message["To"] = recipient
    message["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    message["Auto-Submitted"] = "auto-generated"
    message.set_content(
        f"{OUTCOME_TEXT.get(outcome, 'The notetaker did not record this meeting.')}\n\n"
        f"Meeting: {title}\nDetail: {reason or outcome}\n\nThe notetaker does not retry."
    )
    return message
