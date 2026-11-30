"""Exports (M4): every format from a hand-built fa/ar/en bundle, plus the service."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn
from sqlalchemy import select

from meetings.exports import docx_export, pdf, plain
from meetings.exports.bundle import ExportBundle, ExportSegment, consent_line
from meetings.exports.service import latest_artifacts, render_exports
from meetings.media import MediaStore, sha256_file
from meetings.models import Artifact, Meeting, Notes, Segment, SpeakerTrack

NOTES = {
    "overview": "نتایج CBC امروز آماده می‌شود.",
    "chapters": [{"title": "نتایج", "start_segment_id": 1, "summary": "بحث درباره نتایج"}],
    "decisions": [{"text": "ارسال نتایج امروز", "segment_ids": [1]}],
    "action_items": [
        {"task": "تماس با کلینیک", "owner": "Ahmed", "due": "فردا", "segment_ids": [2]},
        {"task": "Book courier", "owner": "", "due": "", "segment_ids": [3]},
    ],
    "open_questions": [],
    "talk_time": [{"speaker": "Ahmed", "seconds": 8, "percent": 61.5}],
}


@pytest.fixture
def bundle() -> ExportBundle:
    return ExportBundle(
        uid="abc",
        title="Lab ops <weekly>",
        platform="google_meet",
        started_at=datetime(2026, 11, 18, 9, 0),
        duration_ms=3_725_500,
        language="fa",
        attendees=["Ahmed", "Dr. Sara", "Fatma"],
        consent_line="Recorded with consent: notetaker admitted by Dr. Sara at 2026-11-18 09:00.",
        segments=[
            ExportSegment(1, 0, 4000, "Ahmed", "fa", "نتیجه CBC امروز آماده می‌شود"),
            ExportSegment(2, 5000, 9500, "Dr. Sara", "en", "Ahmed, call the clinic <today>"),
            ExportSegment(
                3, 10_000, 12_000, "Fatma", "ar", "زين، بنرسل الفاتورة", low_confidence=True
            ),
            ExportSegment(4, 12_000, 20_000, "", None, "", is_gap=True),
            ExportSegment(
                5, 3_600_000, 3_601_250, "Ahmed", "en", "Thanks", translations={"fa": "ممنون"}
            ),
        ],
        notes=NOTES,
        notes_language="fa",
        notes_version=1,
    )


# --------------------------------------------------------------------- text
def test_txt_has_header_rtl_mark_gap_and_consent(bundle):
    text = plain.transcript_txt(bundle)
    assert text.startswith("Lab ops <weekly>\n2026-11-18 09:00 UTC · 01:02:05 · google_meet")
    assert "[00:00:00] Ahmed: ‏نتیجه CBC" in text
    assert "[00:00:10] Fatma (?): " in text
    assert "[00:00:12–00:00:20 — not transcribed]" in text
    assert text.rstrip().endswith(bundle.consent_line)


def test_srt_and_vtt_cues(bundle):
    srt = plain.transcript_srt(bundle)
    cues = srt.strip().split("\n\n")
    assert len(cues) == 4  # gap skipped
    assert cues[0].startswith("1\n00:00:00,000 --> 00:00:04,000\nAhmed: ")
    assert cues[3].startswith("4\n01:00:00,000 --> 01:00:01,250\n")
    vtt = plain.transcript_vtt(bundle)
    assert vtt.startswith("WEBVTT\n\n00:00:00.000 --> 00:00:04.000\n<v Ahmed>")


def test_json_round_trips_unicode(bundle):
    data = json.loads(plain.transcript_json(bundle))
    assert data["meeting"]["title"] == "Lab ops <weekly>"
    assert data["segments"][2]["low_confidence"] is True
    assert data["segments"][3]["gap"] is True
    assert data["notes"]["overview"].startswith("نتایج")
    assert "\\u" not in plain.transcript_json(bundle)  # readable, not escaped


def test_action_items_csv_has_bom_owner_and_source_time(bundle):
    content = plain.action_items_csv(bundle)
    assert content.startswith("﻿")
    rows = list(csv.reader(io.StringIO(content.lstrip("﻿"))))
    assert rows[0] == ["task", "owner", "due", "source_time"]
    assert rows[1] == ["تماس با کلینیک", "Ahmed", "فردا", "00:00:05"]
    assert rows[2][1] == "unassigned"


def test_markdown(bundle):
    md = plain.transcript_md(bundle)
    assert md.startswith("# Lab ops <weekly>")
    assert "**[00:00:10] Fatma** *(low confidence)*:" in md


# --------------------------------------------------------------------- docx
def _doc(data: bytes):
    return Document(io.BytesIO(data))


def _is_rtl(paragraph) -> bool:
    ppr = paragraph._p.pPr
    return ppr is not None and ppr.find(qn("w:bidi")) is not None


def test_transcript_docx_marks_rtl_paragraphs_only(bundle):
    doc = _doc(docx_export.transcript_docx(bundle))
    by_text = {p.text: p for p in doc.paragraphs}
    persian = next(p for t, p in by_text.items() if "نتیجه CBC" in t)
    english = next(p for t, p in by_text.items() if "call the clinic" in t)
    assert _is_rtl(persian) and not _is_rtl(english)
    run_fonts = persian.runs[-1]._r.rPr.find(qn("w:rFonts"))
    assert run_fonts.get(qn("w:cs")) == "Vazirmatn"
    arabic = next(p for t, p in by_text.items() if "الفاتورة" in t)
    assert arabic.runs[-1]._r.rPr.find(qn("w:rFonts")).get(qn("w:cs")) == "Noto Naskh Arabic"
    assert any("ممنون" in t for t in by_text)  # translation line
    assert doc.sections[0].footer.paragraphs[0].text == bundle.consent_line


def test_summary_docx_uses_notes_language_labels(bundle):
    doc = _doc(docx_export.summary_docx(bundle))
    texts = [p.text for p in doc.paragraphs]
    assert "خلاصه" in texts and "اقدامات" in texts
    assert any("مسئول: Ahmed" in t and "[00:00:05]" in t for t in texts)
    assert any("مسئول: تعیین نشده" in t for t in texts)


# ---------------------------------------------------------------- html/pdf
def test_html_sets_direction_and_escapes_text(bundle):
    html = pdf.render_html(bundle, "transcript")
    assert 'lang="fa" dir="rtl"' in html and 'lang="en" dir="ltr"' in html
    assert "&lt;today&gt;" in html and "<today>" not in html
    assert "Lab ops &lt;weekly&gt;" in html
    summary = pdf.render_html(bundle, "summary")
    assert '<section lang="fa" dir="rtl">' in summary
    assert "[00:00:05]" in summary


def test_pdf_renders_or_reports_unavailable(bundle):
    try:
        data = pdf.transcript_pdf(bundle)
    except pdf.PdfUnavailable:
        pytest.skip("WeasyPrint system libraries not installed here")
    assert data.startswith(b"%PDF")


# ------------------------------------------------------------------ service
def test_consent_lines():
    m = Meeting(platform="google_meet", title="t", consent_method="chat_allow", consent_by="Fatma")
    m.consent_at = datetime(2026, 11, 18, 9, 5)
    assert (
        consent_line(m) == "Recorded with consent: Fatma replied 'allow' at 2026-11-18 09:05 UTC."
    )
    assert consent_line(Meeting(platform="x", title="t")) == "Consent record missing."


@pytest.fixture
def stored(msession):
    m = Meeting(platform="upload", title="Ops", primary_language="en", consent_method="upload")
    msession.add(m)
    msession.flush()
    track = SpeakerTrack(meeting_id=m.id, label="P1", display_name="Ahmed")
    msession.add(track)
    msession.flush()
    seg = Segment(meeting_id=m.id, start_ms=0, end_ms=3000, text_verbatim="hello", language="en")
    seg.speaker_track_id = track.id
    msession.add(seg)
    msession.commit()
    return m


def _no_pdf(_bundle):
    raise pdf.PdfUnavailable("no pango\nmore detail")


def test_service_writes_versioned_artifacts(msession, mpolicy, stored, tmp_path):
    media = MediaStore(tmp_path)
    formats = {
        "transcript.txt": ("transcript", plain.transcript_txt, False),
        "transcript.pdf": ("transcript", _no_pdf, False),
        "summary.docx": ("summary", docx_export.summary_docx, True),
    }
    run = render_exports(msession, stored, mpolicy, media, formats=formats)
    assert run.version == 1
    assert [a.name for a in run.artifacts] == ["transcript.txt"]
    assert run.skipped == {"transcript.pdf": "no pango", "summary.docx": "no notes"}
    artifact = run.artifacts[0]
    assert artifact.path.endswith("exports/v1/transcript.txt")
    assert artifact.sha256 == sha256_file(Path(artifact.path))
    assert "Ahmed: hello" in open(artifact.path, encoding="utf-8").read()

    msession.add(Notes(meeting_id=stored.id, version=1, language="en", content=NOTES))
    msession.flush()
    again = render_exports(msession, stored, mpolicy, media, formats=formats)
    assert again.version == 2 and "summary.docx" not in again.skipped
    assert {a.name for a in latest_artifacts(msession, stored.id)} == {
        "transcript.txt",
        "summary.docx",
    }
    assert msession.scalar(select(Artifact).where(Artifact.version == 1)) is not None


def test_failed_notes_are_not_exported(msession, mpolicy, stored, tmp_path):
    msession.add(Notes(meeting_id=stored.id, version=1, language="en", error="boom"))
    msession.flush()
    formats = {"summary.docx": ("summary", docx_export.summary_docx, True)}
    run = render_exports(msession, stored, mpolicy, MediaStore(tmp_path), formats=formats)
    assert run.skipped == {"summary.docx": "no notes"}


def test_direction_from_first_strong_character():
    assert pdf.direction("جلسه هفتگی / Lab weekly") == "rtl"
    assert pdf.direction("[12] Lab جلسه") == "ltr"
    assert pdf.direction("123 ") == "ltr"


def test_pdf_footer_text_is_css_escaped_not_html_escaped():
    from meetings.exports.pdf import css_string

    assert css_string("replied 'allow'") == '"replied \\000027 allow\\000027 "'
    hostile = css_string('Eve</style><script>x"')
    assert "<" not in hostile and '"' not in hostile[1:-1]
