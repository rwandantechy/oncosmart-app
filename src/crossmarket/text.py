"""Text normalisation shared by quote checks, lot keys and company keys."""

from __future__ import annotations

import re
import unicodedata

_PUNCTUATION = str.maketrans(
    {"–": "-", "—": "-", "‑": "-", "’": "'", "‘": "'", "“": '"', "”": '"', " ": " "}
)


def plain(text: str | None) -> str:
    """Casefolded text with unified dashes, quotes and whitespace."""
    value = unicodedata.normalize("NFKC", text or "").translate(_PUNCTUATION).casefold()
    return re.sub(r"\s+", " ", value).strip()


def contains(haystack: str | None, needle: str | None) -> bool:
    """Whether ``needle`` occurs in ``haystack`` after normalisation."""
    needle = plain(needle)
    return bool(needle) and needle in plain(haystack)
