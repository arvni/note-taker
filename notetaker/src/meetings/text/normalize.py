"""Persian / Arabic text handling (spec §4.4, §4.4.1, §9).

Two different jobs, kept apart on purpose:

* :func:`display_persian` fixes Persian text for people to read (Persian ی/ک,
  tidy ZWNJ). Arabic text is never "fixed" into Persian or the other way round.
* :func:`for_scoring` is the aggressive normalisation used **only** to compute
  WER/CER, where spelling variation would otherwise count as errors.
"""

from __future__ import annotations

import re
import unicodedata

ZWNJ = "‌"
_TATWEEL = "ـ"
_DIACRITICS = re.compile(r"[ً-ٰٟۖ-ۭ]")
_ARABIC_SCRIPT = re.compile(r"[؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿]")
_LATIN = re.compile(r"[A-Za-z]")
# Letters that exist in Persian but not in Arabic, and the reverse.
_PERSIAN_ONLY = set("پچژگ") | {"ی", "ک"}
_ARABIC_ONLY = set("ةيكىؤ") | {"ـ"}


def detect_language(text: str, fallback: str | None = None) -> str | None:
    """Rough per-segment language from the script used (fa / ar / en).

    The provider reports one language per chunk; meetings switch language
    mid-chunk, so each segment is classified again from its letters.
    """
    arabic_letters = _ARABIC_SCRIPT.findall(text)
    latin_letters = _LATIN.findall(text)
    if not arabic_letters and not latin_letters:
        return fallback
    if len(latin_letters) > len(arabic_letters):
        return "en"
    persian = sum(ch in _PERSIAN_ONLY for ch in text)
    arabic = sum(ch in _ARABIC_ONLY for ch in text)
    if persian > arabic:
        return "fa"
    if arabic > persian:
        return "ar"
    return fallback if fallback in ("fa", "ar") else "ar"


def display_persian(text: str) -> str:
    text = text.replace("ي", "ی").replace("ك", "ک").replace(_TATWEEL, "")
    text = re.sub(rf"\s*{ZWNJ}\s*", ZWNJ, text)
    return re.sub(rf"{ZWNJ}+", ZWNJ, text)


def for_scoring(text: str) -> str:
    """Normalisation for WER/CER only. Never shown to people."""
    text = unicodedata.normalize("NFKC", text).lower()
    text = _DIACRITICS.sub("", text).replace(_TATWEEL, "")
    for src in "أإآٱ":
        text = text.replace(src, "ا")
    text = text.replace("ة", "ه").replace("ى", "ي").replace("ی", "ي").replace("ک", "ك")
    text = text.replace(ZWNJ, " ")
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(text.split())
