"""A published notice at a glance: what kind, what went wrong, which lots.

Built from the saved record only, without AI, so every search result gets one.
Each value is read from the regulator's own text or left empty: nothing is
guessed. The public page words the codes; the regulator's wording stays shown.
"""

from __future__ import annotations

import re
from typing import Any

from src.crossmarket.applicability import hints, scope_hint
from src.crossmarket.lots import lots_from_text

MAX_LOTS = 6
MAX_EVENT = 240

# What went wrong, read from the regulator's category wording. Order matters:
# the first match wins, so narrower patterns come before broader ones.
_PROBLEMS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (code, re.compile(pattern, re.I))
    for code, pattern in (
        ("sterility", r"steril"),
        ("contamination", r"contaminat|microbial"),
        ("foreign_tablet", r"foreign tablet"),
        ("particles", r"particulate|foreign (?:substance|matter|particle)"),
        ("potency_low", r"sub-?\s?potent"),
        ("potency_high", r"super-?\s?potent"),
        ("impurities", r"impurit|degradation"),
        ("dissolution", r"dissolution"),
        ("stability", r"stability|expiry"),
        ("temperature", r"temperature"),
        ("container", r"container|closure|leak"),
        ("appearance", r"discolou?r"),
        ("manufacturing", r"cgmp|processing control"),
        ("labelling", r"label"),
        ("specification", r"failed|out of specification|specification"),
    )
)
# "Category - detail", "Category: detail", "Category; detail", "Category. detail".
_CATEGORY = re.compile(
    r"^(?P<category>.{3,80}?)(?:\s+[-–]\s+|:\s+|;\s+|\.\s+)(?P<detail>.+)$", re.S
)
_LEADING_PUNCTUATION = " .,:;-–"
_SUPPLY = re.compile(r"\bsupply\b", re.I)
_SHORTAGE = re.compile(r"\b(?:shortage|importation)\b", re.I)


def _problem(*texts: str | None) -> str | None:
    for text in texts:
        for code, pattern in _PROBLEMS:
            if text and pattern.search(text):
                return code
    return None


def _clip(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= MAX_EVENT:
        return text
    return text[:MAX_EVENT].rsplit(" ", 1)[0].rstrip(_LEADING_PUNCTUATION) + "…"


def _sentence_case(text: str) -> str:
    return text[:1].upper() + text[1:]


def _event(reason: str, more_info: str) -> tuple[str, str | None]:
    """Return the regulator's category and, when it says more, what happened."""
    # A category such as Health Canada's "Product safety - Adverse reaction": the
    # saved notice text repeats it as a prefix and then names the event.
    if reason and more_info.casefold().startswith(reason.casefold()):
        rest = more_info[len(reason) :].lstrip(_LEADING_PUNCTUATION)
        if len(rest) >= 15:
            return reason, _sentence_case(_clip(rest))
    found = _CATEGORY.match(reason)
    if found and len(found["detail"].strip()) >= 15:
        return found["category"].strip(), _sentence_case(_clip(found["detail"].strip()))
    if len(reason) > 60:
        return "", _clip(reason)
    return reason, None


def _kind(source_id: str, reason: str, text: str, problem: str | None) -> str | None:
    hinted = {hint.notice_type for hint in hints(text)}
    for kind in ("counterfeit", "unauthorised"):
        if kind in hinted:
            return kind
    lowered = reason.casefold()
    if lowered.startswith("new safety information") or "safety_communication" in hinted:
        return "safety_warning"
    if _SUPPLY.search(reason) or _SHORTAGE.search(text):
        return "supply"
    if problem == "labelling" or "labelling" in hinted:
        return "labelling"
    if problem or lowered.startswith("product quality") or source_id == "FDA_US":
        # Every FDA enforcement report is a recall of a product with a defect.
        return "quality_problem"
    return None


def glance(record: dict[str, Any]) -> dict[str, Any]:
    reason = " ".join(str(record.get("reason") or "").split())
    more_info = " ".join(str(record.get("more_info") or "").split())
    text = f"{reason}\n{more_info}"
    category, event = _event(reason, more_info)
    problem = _problem(category, event, reason)
    kind = _kind(str(record.get("source_id") or ""), reason, text, problem)
    if event is None and problem is None and reason:
        # No plain wording for this category: the regulator's own words are the event.
        event = _clip(reason)

    lots: list[str] = []
    if kind in {"safety_warning", "supply"}:
        scope = "not_applicable"
    elif scope_hint(text)[0] == "all_lots":
        scope = "all_lots"
    else:
        lots = lots_from_text(text)
        scope = "listed_lots" if lots else "not_stated"
    return {
        "kind": kind,
        "compounded": "compounded" in {hint.notice_type for hint in hints(text)},
        "problem": problem if kind not in {"safety_warning", "supply"} else None,
        "event": event,
        "scope": scope,
        "lots": lots[:MAX_LOTS],
        "lot_count": len(lots),
    }
