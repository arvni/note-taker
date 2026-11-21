"""PDF exports: HTML (jinja2) → WeasyPrint.

WeasyPrint shapes Persian and Arabic through Pango/HarfBuzz and applies the
Unicode bidi algorithm, which is what makes mixed fa/ar/en lines render in the
right order. Fonts come from the system (the Docker image installs Vazirmatn
and Noto); WeasyPrint embeds the subsets it uses into the PDF.
"""

from __future__ import annotations

import unicodedata
from functools import lru_cache

from jinja2 import Environment, PackageLoader, select_autoescape
from markupsafe import Markup

from meetings.exports.bundle import ExportBundle, clock
from meetings.exports.docx_export import _PALETTE, labels


def iso(text: str) -> str:
    """Bidi-isolate a fragment (FSI … PDI) so a Latin name or timestamp keeps its
    place inside a right-to-left line."""
    return f"\u2068{text}\u2069" if text else ""


def direction(text: str) -> str:
    """Direction from the first strong character (what ``dir="auto"`` would do;
    WeasyPrint doesn't support ``auto``)."""
    for ch in text or "":
        kind = unicodedata.bidirectional(ch)
        if kind in ("R", "AL"):
            return "rtl"
        if kind == "L":
            return "ltr"
    return "ltr"


class PdfUnavailable(RuntimeError):
    """WeasyPrint or its system libraries are not installed."""


def css_string(text: str) -> Markup:
    """Text for a CSS string (``content: "…"``), safe inside <style>.

    HTML escaping is wrong there (CSS shows "&#39;" literally), so every
    character that is not a letter, digit or space becomes a CSS escape;
    names can hold anything, including "</style>".
    """
    # CSS swallows one space after an escape: add one so real spaces survive.
    out = "".join(c if c.isalnum() or c == " " else f"\\{ord(c):06x} " for c in text)
    return Markup(f'"{out}"')


@lru_cache(maxsize=1)
def _env() -> Environment:
    env = Environment(
        loader=PackageLoader("meetings.exports", "templates"),
        autoescape=select_autoescape(["html"]),
    )
    env.filters["css_string"] = css_string
    return env


def render_html(bundle: ExportBundle, kind: str) -> str:
    language = (bundle.notes_language if kind == "summary" else bundle.language) or "en"
    starts = {s.id: s.start_ms for s in bundle.segments}
    colours: dict[str, str] = {}

    def colour(name: str) -> str:
        return colours.setdefault(name, _PALETTE[len(colours) % len(_PALETTE)])

    def cite(ids: list[int]) -> str:
        times = sorted(clock(starts[i]) for i in ids if i in starts)
        return f"[{', '.join(times[:3])}]" if times else ""

    started = bundle.started_at.strftime("%Y-%m-%d %H:%M UTC") if bundle.started_at else ""
    return (
        _env()
        .get_template("document.html")
        .render(
            bundle=bundle,
            kind=kind,
            notes=bundle.notes,
            language=language,
            t=labels(language),
            started=started,
            duration=clock(bundle.duration_ms),
            clock=clock,
            cite=cite,
            colour=colour,
            iso=iso,
            direction=direction,
            chapter_time=lambda sid: clock(starts.get(sid, 0)),
        )
    )


@lru_cache(maxsize=1)
def _weasyprint_html():
    """Import WeasyPrint once per process.

    A failed import means its native libraries (pango/cairo) are missing; trying
    to load them again on every render is pointless and can destabilise cffi.
    """
    try:
        from weasyprint import HTML
    except (ImportError, OSError) as exc:  # OSError: missing pango/cairo libraries
        return f"WeasyPrint is not usable here: {exc}"
    return HTML


def html_to_pdf(html: str) -> bytes:
    loaded = _weasyprint_html()
    if isinstance(loaded, str):
        raise PdfUnavailable(loaded)
    return loaded(string=html).write_pdf()


def transcript_pdf(bundle: ExportBundle) -> bytes:
    return html_to_pdf(render_html(bundle, "transcript"))


def summary_pdf(bundle: ExportBundle) -> bytes:
    return html_to_pdf(render_html(bundle, "summary"))
