"""Lot and batch codes: one normal form, and a conservative reader for notice text.

Manufacturers assign lot codes, so the same code from the same manufacturer
can appear on packs in several markets. A shared code is a candidate link, not
proof that two packs are the same: unrelated products can reuse short codes.
"""

from __future__ import annotations

import re
import unicodedata

_PREFIX = re.compile(r"^(?:lot|batch)(?:\s*(?:no\.?|number|#))?\s*[:#.]?\s*", re.I)
_KEYWORD = re.compile(
    r"\b(?:lots?|batch(?:es)?)\b(?:\s*(?:nos?\.?|numbers?|#'?s?|#))?\s*[:#.]?", re.I
)
# A lot list ends where the notice moves on to another identifier or a company.
_STOP = re.compile(
    r"\b(?:ndc|upc|din|gtin|formula id|reorder|manufactured|mfd|mfg|distributed|"
    r"marketed|packaged|rx only|also labeled|recalling firm)\b",
    re.I,
)
_MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATES = re.compile(
    # Remove an expiry label and only the numeric date right after it: a
    # header such as "Lot, expiry: RPTH0125A" still lists the lot code next.
    r"\b(?:exp(?:iry|iration)?(?:\s*date)?|bud|use by|discard by)\b\s*[:.]?\s*(?:\d[\d/.\-]*)?"
    rf"|\b{_MONTHS}\s+\d{{1,2}},?\s+\d{{4}}"
    r"|\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b|\b\d{1,2}/\d{4}\b",
    re.I,
)
_TOKEN = re.compile(r"(?<![\w-])[A-Za-z0-9][A-Za-z0-9\-/.]{1,30}[A-Za-z0-9](?![\w-])")
# Codes that look like dates, times, doses or barcodes rather than lots.
_NOT_LOT = re.compile(
    r"(?:19|20)\d{2}|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)\d{2,4}|\d{1,2}(?:am|pm)"
    r"|\d{14}|\d{1,4}(?:MG|ML|MCG|G|MBQ|MCI)"
    r"|\d{1,3}(?:MONTH|WEEK|DAY|YEAR|HOUR|HR|MIN)S?",
    re.I,
)
_NO_LOT = re.compile(r"\bnot able to identify\b|\bunknown lots?\b|\ball lots\b", re.I)
WINDOW = 400


def normalize_lot(value: str | None) -> str | None:
    """Uppercase code without labels, spaces or separators, or None if implausible."""
    text = unicodedata.normalize("NFKC", value or "").strip()
    text = _PREFIX.sub("", text)
    code = re.sub(r"[\s\-/.]", "", text).upper()
    if not 3 <= len(code) <= 30 or not code.isalnum() or not re.search(r"\d", code):
        return None
    return code


def lots_from_text(text: str | None) -> list[str]:
    """Codes that follow a lot or batch label, in order and without repeats.

    The reader keeps only tokens with a digit inside the labelled span, removes
    expiry and beyond-use dates first, and stops at the next identifier.
    """
    found: dict[str, None] = {}
    for match in _KEYWORD.finditer(text or ""):
        span = text[match.end() : match.end() + WINDOW]
        stop = _STOP.search(span)
        span = span[: stop.start()] if stop else span
        if _NO_LOT.search(span[:80]):
            continue
        span = _DATES.sub(" ", span)
        for token in _TOKEN.findall(span):
            code = normalize_lot(token)
            if code and len(code) >= 4 and not _NOT_LOT.fullmatch(code):
                found.setdefault(code, None)
    return list(found)
