"""Exports stage: render every format into a new version folder (spec §6.2).

Each run writes ``exports/v<n>/`` and one ``Artifact`` row per file, where
``n`` follows the notes version (a rename or notes edit means a new version;
deliveries reference the version they sent). A format whose renderer is not
available here (PDF without WeasyPrint's system libraries) is skipped and
reported, never faked.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from meetings.config import MeetingsPolicy
from meetings.exports import docx_export, pdf, plain
from meetings.exports.bundle import ExportBundle, load_bundle
from meetings.media import MediaStore, sha256_file
from meetings.models import Artifact, Meeting
from meetings.notes.service import latest_notes

logger = logging.getLogger(__name__)

Renderer = Callable[[ExportBundle], str | bytes]

# name → (kind, renderer, needs_notes)
FORMATS: dict[str, tuple[str, Renderer, bool]] = {
    "summary.txt": ("summary", plain.summary_txt, True),
    "summary.docx": ("summary", docx_export.summary_docx, True),
    "summary.pdf": ("summary", pdf.summary_pdf, True),
    "action_items.csv": ("action_items", plain.action_items_csv, True),
    "transcript.docx": ("transcript", docx_export.transcript_docx, False),
    "transcript.pdf": ("transcript", pdf.transcript_pdf, False),
    "transcript.txt": ("transcript", plain.transcript_txt, False),
    "transcript.md": ("transcript", plain.transcript_md, False),
    "transcript.srt": ("captions", plain.transcript_srt, False),
    "transcript.vtt": ("captions", plain.transcript_vtt, False),
    "transcript.json": ("data", plain.transcript_json, False),
}


@dataclass(slots=True)
class ExportRun:
    version: int
    artifacts: list[Artifact] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)


def next_export_version(session: Session, meeting_id: int) -> int:
    current = session.scalar(
        select(func.max(Artifact.version)).where(Artifact.meeting_id == meeting_id)
    )
    return (current or 0) + 1


def latest_artifacts(session: Session, meeting_id: int) -> list[Artifact]:
    version = session.scalar(
        select(func.max(Artifact.version)).where(Artifact.meeting_id == meeting_id)
    )
    if version is None:
        return []
    return list(
        session.scalars(
            select(Artifact)
            .where(Artifact.meeting_id == meeting_id, Artifact.version == version)
            .order_by(Artifact.name)
        )
    )


def render_exports(
    session: Session,
    meeting: Meeting,
    policy: MeetingsPolicy,
    media: MediaStore,
    *,
    formats: dict[str, tuple[str, Renderer, bool]] | None = None,
) -> ExportRun:
    formats = formats if formats is not None else FORMATS
    notes = latest_notes(session, meeting.id)
    bundle = load_bundle(session, meeting, notes, policy.arabic.review_threshold)
    run = ExportRun(version=next_export_version(session, meeting.id))
    folder = media.exports_dir(meeting.uid, run.version)

    for name, (kind, renderer, needs_notes) in formats.items():
        if needs_notes and not bundle.notes:
            run.skipped[name] = "no notes"
            continue
        try:
            content = renderer(bundle)
        except pdf.PdfUnavailable as exc:
            logger.warning("skipping %s: %s", name, exc)
            run.skipped[name] = str(exc).splitlines()[0]
            continue
        path = folder / name
        if isinstance(content, str):
            path.write_text(content, encoding="utf-8")
        else:
            path.write_bytes(content)
        artifact = Artifact(
            meeting_id=meeting.id,
            name=name,
            kind=kind,
            path=str(path),
            sha256=sha256_file(path),
            version=run.version,
        )
        session.add(artifact)
        run.artifacts.append(artifact)
    session.flush()
    return run
