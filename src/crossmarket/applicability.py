"""Which cross-market questions a notice can answer, by kind of notice.

A compounded syringe has no registration anywhere; a counterfeit is not the
genuine product; a safety communication is about a substance, not a lot. The
kind of notice is decided by a reviewer. The hints below only point at text
that suggests a kind, with the phrase that triggered each hint.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

NoticeType = Literal[
    "quality_defect",
    "labelling",
    "counterfeit",
    "compounded",
    "unauthorised",
    "safety_communication",
    "unclear",
]
Scope = Literal["listed_lots", "all_lots", "unclear"]
Question = Literal[
    "registered_elsewhere",
    "same_presentation",
    "lot_elsewhere",
    "local_action",
]
Answerable = Literal["applies", "not_applicable", "different_meaning", "needs_review"]

QUESTIONS: tuple[Question, ...] = (
    "registered_elsewhere",
    "same_presentation",
    "lot_elsewhere",
    "local_action",
)

_HINTS: tuple[tuple[NoticeType, re.Pattern[str]], ...] = (
    ("counterfeit", re.compile(r"\b(?:counterfeits?|falsified|fakes?|spurious)\b", re.I)),
    (
        "compounded",
        re.compile(
            r"\b(?:compound(?:ed|ing|er)|outsourcing facility|503b|formula id)\b|\bBUD\b", re.I
        ),
    ),
    (
        "unauthorised",
        re.compile(
            r"\b(?:no market(?:ing)? authori[sz]ation|unapproved|not authori[sz]ed|"
            r"unregistered|not registered)\b",
            re.I,
        ),
    ),
    ("labelling", re.compile(r"\b(?:mislabel(?:l)?ed|labell?ing error|incorrect label)\b", re.I)),
    (
        "safety_communication",
        re.compile(r"\b(?:drug safety update|safety communication|dear healthcare)\b", re.I),
    ),
)
_ALL_LOTS = re.compile(r"\ball (?:lots|batches)\b|\ball ndcs\b", re.I)

_MATRIX: dict[NoticeType, dict[Question, tuple[Answerable, str]]] = {
    "quality_defect": {
        "registered_elsewhere": ("applies", "The same product may be authorised in other markets."),
        "same_presentation": ("applies", "Compare strength, form, pack and manufacturer."),
        "lot_elsewhere": (
            "applies",
            "Lots need distribution evidence or another notice naming them.",
        ),
        "local_action": ("applies", "Each market's regulator decides its own action."),
    },
    "labelling": {
        "registered_elsewhere": ("applies", "Other markets can use a different label."),
        "same_presentation": ("applies", "A label error usually affects one market's packs only."),
        "lot_elsewhere": ("applies", "Packs for other markets may carry a different label."),
        "local_action": ("applies", "Each market's regulator decides its own action."),
    },
    "counterfeit": {
        "registered_elsewhere": (
            "different_meaning",
            "Registration concerns the genuine product. It helps identify authentic packs only.",
        ),
        "same_presentation": (
            "not_applicable",
            "A falsified pack is not a registered presentation.",
        ),
        "lot_elsewhere": (
            "different_meaning",
            "Look for the same falsified batch codes reported in other markets.",
        ),
        "local_action": ("applies", "Other regulators may warn about the same falsified product."),
    },
    "compounded": {
        "registered_elsewhere": (
            "not_applicable",
            "Compounded products are not authorised products.",
        ),
        "same_presentation": ("not_applicable", "No registered presentation exists to compare."),
        "lot_elsewhere": (
            "needs_review",
            "Distribution is limited to what the compounder reports.",
        ),
        "local_action": (
            "not_applicable",
            "Other markets do not regulate this compounder's output.",
        ),
    },
    "unauthorised": {
        "registered_elsewhere": (
            "applies",
            "A product unauthorised in one market may be authorised in another.",
        ),
        "same_presentation": ("applies", "Compare against the product authorised elsewhere."),
        "lot_elsewhere": ("applies", "Lots need distribution evidence."),
        "local_action": ("applies", "Each market's regulator decides its own action."),
    },
    "safety_communication": {
        "registered_elsewhere": (
            "applies",
            "The advice concerns the substance wherever it is used.",
        ),
        "same_presentation": ("needs_review", "Check whether the advice names a presentation."),
        "lot_elsewhere": ("not_applicable", "Safety advice is not about specific lots."),
        "local_action": ("applies", "Other regulators may publish their own advice."),
    },
}


@dataclass(frozen=True)
class Hint:
    notice_type: NoticeType
    phrase: str


def hints(text: str | None) -> list[Hint]:
    found: dict[NoticeType, Hint] = {}
    for notice_type, pattern in _HINTS:
        match = pattern.search(text or "")
        if match:
            found.setdefault(notice_type, Hint(notice_type, match.group(0)))
    return list(found.values())


def scope_hint(text: str | None) -> tuple[Scope, str | None]:
    match = _ALL_LOTS.search(text or "")
    return ("all_lots", match.group(0)) if match else ("unclear", None)


def questions(notice_type: NoticeType) -> dict[Question, dict[str, str]]:
    if notice_type == "unclear":
        return {
            question: {"status": "needs_review", "reason": "Confirm the kind of notice first."}
            for question in QUESTIONS
        }
    return {
        question: {"status": status, "reason": reason}
        for question, (status, reason) in _MATRIX[notice_type].items()
    }
