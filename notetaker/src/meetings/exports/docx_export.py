"""Word exports with correct right-to-left handling (spec §6.2).

Persian and Arabic paragraphs get ``w:bidi`` (paragraph direction) and their
runs ``w:rtl`` plus a complex-script font, so Word shapes and orders them
correctly; embedded English words are then placed by Word's own bidi rules.
"""

from __future__ import annotations

import io

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from meetings.exports.bundle import ExportBundle, clock

CS_FONT = {"fa": "Vazirmatn", "ar": "Noto Naskh Arabic"}
LATIN_FONT = "Noto Sans"
_PALETTE = ["1F5FAD", "B04A12", "2E7D32", "7B3FA0", "8A6D00", "00727A", "A0204D", "4E5B6E"]
LABELS = {
    "en": {"overview": "Overview", "decisions": "Decisions", "actions": "Action items",
           "questions": "Open questions", "chapters": "Chapters", "talk": "Talk time",
           "owner": "Owner", "due": "Due", "unassigned": "unassigned", "transcript": "Transcript"},
    "fa": {"overview": "خلاصه", "decisions": "تصمیم‌ها", "actions": "اقدامات",
           "questions": "پرسش‌های باز", "chapters": "بخش‌ها", "talk": "زمان صحبت",
           "owner": "مسئول", "due": "مهلت", "unassigned": "تعیین نشده", "transcript": "متن کامل"},
    "ar": {"overview": "ملخص", "decisions": "القرارات", "actions": "المهام",
           "questions": "أسئلة مفتوحة", "chapters": "الأقسام", "talk": "وقت الحديث",
           "owner": "المسؤول", "due": "الموعد", "unassigned": "غير محدد",
           "transcript": "النص الكامل"},
}  # fmt: skip


def labels(language: str | None) -> dict[str, str]:
    return LABELS.get(language or "en", LABELS["en"])


def _set_rtl(paragraph, language: str) -> None:
    ppr = paragraph._p.get_or_add_pPr()
    bidi = OxmlElement("w:bidi")
    ppr.append(bidi)
    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    for run in paragraph.runs:
        _rtl_run(run, language)


def _rtl_run(run, language: str) -> None:
    rpr = run._r.get_or_add_rPr()
    rtl = OxmlElement("w:rtl")
    rpr.append(rtl)
    fonts = rpr.find(qn("w:rFonts"))
    if fonts is None:
        fonts = OxmlElement("w:rFonts")
        rpr.append(fonts)
    fonts.set(qn("w:cs"), CS_FONT.get(language, CS_FONT["fa"]))


def _base_document() -> Document:
    document = Document()
    style = document.styles["Normal"]
    style.font.name = LATIN_FONT
    style.font.size = Pt(10.5)
    return document


def _para(document, text: str, language: str | None, *, bold: bool = False, style=None):
    paragraph = document.add_paragraph(style=style)
    run = paragraph.add_run(text)
    run.bold = bold
    if language in CS_FONT:
        _set_rtl(paragraph, language)
    return paragraph


def _heading(document, text: str, language: str | None, level: int = 1):
    heading = document.add_heading(text, level=level)
    if language in CS_FONT:
        _set_rtl(heading, language)
    return heading


def _meta(document, bundle: ExportBundle) -> None:
    started = bundle.started_at.strftime("%Y-%m-%d %H:%M UTC") if bundle.started_at else ""
    meta = document.add_paragraph()
    meta.add_run(f"{started} · {clock(bundle.duration_ms)} · {bundle.platform}\n").italic = True
    meta.add_run(", ".join(bundle.attendees)).italic = True


def _footer(document, bundle: ExportBundle) -> None:
    footer = document.sections[0].footer.paragraphs[0]
    footer.text = bundle.consent_line
    footer.runs[0].font.size = Pt(8)


def transcript_docx(bundle: ExportBundle) -> bytes:
    document = _base_document()
    document.add_heading(bundle.title, level=0)
    _meta(document, bundle)
    colours: dict[str, str] = {}
    for seg in bundle.segments:
        if seg.is_gap:
            p = document.add_paragraph()
            r = p.add_run(f"[{clock(seg.start_ms)}–{clock(seg.end_ms)} — not transcribed]")
            r.italic = True
            continue
        colour = colours.setdefault(seg.speaker, _PALETTE[len(colours) % len(_PALETTE)])
        paragraph = document.add_paragraph()
        stamp = paragraph.add_run(f"[{clock(seg.start_ms)}] ")
        stamp.font.color.rgb = RGBColor.from_string("777777")
        name = paragraph.add_run(f"{seg.speaker}{' (?)' if seg.low_confidence else ''}: ")
        name.bold = True
        name.font.color.rgb = RGBColor.from_string(colour)
        paragraph.add_run(seg.text)
        if seg.rtl:
            _set_rtl(paragraph, seg.language)
        for lang, text in seg.translations.items():
            _para(document, f"   ↳ {text}", lang).runs[0].italic = True
    _footer(document, bundle)
    return _save(document)


def summary_docx(bundle: ExportBundle) -> bytes:
    notes = bundle.notes or {}
    language = bundle.notes_language or "en"
    t = labels(language)
    starts = {s.id: s.start_ms for s in bundle.segments}

    def cite(ids: list[int]) -> str:
        times = sorted(clock(starts[i]) for i in ids if i in starts)
        return f"  [{', '.join(times[:3])}]" if times else ""

    document = _base_document()
    document.add_heading(bundle.title, level=0)
    _meta(document, bundle)
    _heading(document, t["overview"], language)
    _para(document, notes.get("overview", ""), language)

    if notes.get("decisions"):
        _heading(document, t["decisions"], language)
        for item in notes["decisions"]:
            _para(document, item["text"] + cite(item["segment_ids"]), language, style="List Bullet")
    if notes.get("action_items"):
        _heading(document, t["actions"], language)
        for item in notes["action_items"]:
            owner = item.get("owner") or t["unassigned"]
            due = f" · {t['due']}: {item['due']}" if item.get("due") else ""
            text = f"{item['task']} — {t['owner']}: {owner}{due}{cite(item['segment_ids'])}"
            _para(document, text, language, style="List Bullet")
    if notes.get("open_questions"):
        _heading(document, t["questions"], language)
        for item in notes["open_questions"]:
            _para(document, item["text"] + cite(item["segment_ids"]), language, style="List Bullet")
    if notes.get("chapters"):
        _heading(document, t["chapters"], language)
        for chapter in notes["chapters"]:
            start = clock(starts.get(chapter["start_segment_id"], 0))
            _para(document, f"{start} {chapter['title']}", language, bold=True)
            _para(document, chapter["summary"], language)
    if notes.get("talk_time"):
        _heading(document, t["talk"], language)
        for row in notes["talk_time"]:
            _para(document, f"{row['speaker']}: {row['percent']}%", language)
    _footer(document, bundle)
    return _save(document)


def _save(document) -> bytes:
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()
