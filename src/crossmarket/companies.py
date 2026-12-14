"""Company names with the role the notice gives them.

A notice often names several firms: "Manufactured for: Accord ... Manufactured
by: Intas". The role decides what a match means. The same manufacturer behind
two brands is the strongest cross-market signal; the same distributor is weak.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .text import plain

Role = Literal[
    "manufacturer",
    "manufactured_for",
    "marketing_authorisation_holder",
    "distributor",
    "packager",
    "compounder",
    "recalling_firm",
]

_ROLES: tuple[tuple[Role, str], ...] = (
    ("manufactured_for", r"(?:manufactured|mfd\.?|mfg\.?|made)\s+for"),
    (
        "manufacturer",
        r"(?:manufactured|mfd\.?|mfg\.?|made)(?:\s+in\s+[A-Z][\w ]{1,30}?)?\s+by|manufacturer|mfg",
    ),
    ("packager", r"(?:re)?packaged(?:\s+and\s+distributed)?\s+by|repackaged\s+by"),
    ("distributor", r"distributed\s+by|marketed\s+by"),
    ("compounder", r"compounded\s+by"),
    (
        "marketing_authorisation_holder",
        r"marketing\s+authori[sz]ation\s+holder|licence\s+holder|license\s+holder",
    ),
)
_LABEL = re.compile(
    "|".join(f"(?P<{role}>\\b(?:{pattern})\\b)\\s*[:\\-]?\\s*" for role, pattern in _ROLES), re.I
)
# A name runs to the next comma, semicolon, sentence end or a new labelled part.
_NAME = re.compile(
    r"([A-Z][\w&.'\- ]{1,80}?)"
    r"(?=\s*(?:,|;|\.\s|\s+(?i:for|by)\b|\s+NDC\b|\s+Lot\b|\s+in\s+[A-Z]|$))"
)
_SUFFIX = re.compile(
    r"\b(?:inc|llc|ltd|limited|pvt|private|gmbh|srl|s\.?l|s\.?a|ag|plc|corp|corporation|"
    r"company|co|lp|bv|nv|spa|kg|usa|us|u\.?s\.?a?|international)\b\.?",
    re.I,
)


@dataclass(frozen=True)
class Company:
    name: str
    role: Role
    quote: str

    @property
    def key(self) -> str:
        return company_key(self.name)


def company_key(name: str) -> str:
    """A comparison key that ignores legal form, punctuation and case.

    It does not merge corporate families: "Genentech" and "Roche" stay
    distinct until a reviewed company graph links them.
    """
    value = _SUFFIX.sub(" ", plain(name))
    return re.sub(r"[^\w]+", " ", value).strip()


def companies_from_text(text: str | None) -> list[Company]:
    found: dict[tuple[str, str], Company] = {}
    for label in _LABEL.finditer(text or ""):
        role = next(name for name, value in label.groupdict().items() if value)
        name = _NAME.match(text, label.end())
        if not name:
            continue
        value = name.group(1).strip(" .")
        if len(company_key(value)) < 3:
            continue
        quote = text[label.start() : name.end()].strip()
        found.setdefault((company_key(value), role), Company(value, role, quote))
        # "Mfd. by: Sindan Pharma SRL For BluePoint Laboratories": a capitalised
        # "For" straight after a manufacturer names the firm it made the product for.
        client = _CLIENT.match(text, name.end()) if role == "manufacturer" else None
        client_name = _NAME.match(text, client.end()) if client else None
        if client_name and len(company_key(client_name.group(1))) >= 3:
            value = client_name.group(1).strip(" .")
            quote = text[label.start() : client_name.end()].strip()
            found.setdefault(
                (company_key(value), "manufactured_for"), Company(value, "manufactured_for", quote)
            )
    return list(found.values())


_CLIENT = re.compile(r"\s+For:?\s+(?=[A-Z])")
