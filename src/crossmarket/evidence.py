"""The structured reading of one notice, and the check that keeps it honest.

A language model proposes the reading. Every value must carry a verbatim
quote, and ``verify`` keeps a value only when that quote occurs in the source
text and the value occurs in the quote. Anything else is returned as rejected,
with a reason, so a reviewer can see what the model claimed and why it failed.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from .applicability import NoticeType, Scope
from .companies import Role
from .lots import normalize_lot
from .text import contains

MAX_QUOTE = 600


class Quoted(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = Field(min_length=1, max_length=300)
    quote: str = Field(min_length=1, max_length=MAX_QUOTE)


class QuotedLot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lot: str = Field(min_length=1, max_length=60)
    expiry: str | None = Field(default=None, max_length=40)
    quote: str = Field(min_length=1, max_length=MAX_QUOTE)


class QuotedCompany(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    role: Role
    quote: str = Field(min_length=1, max_length=MAX_QUOTE)


class ExtractedProduct(BaseModel):
    """One affected product or presentation, as the notice describes it."""

    model_config = ConfigDict(extra="forbid")
    name: Quoted
    generic_names: list[Quoted] = Field(default_factory=list, max_length=10)
    strength: Quoted | None = None
    dosage_form: Quoted | None = None
    pack: Quoted | None = None
    product_codes: list[Quoted] = Field(default_factory=list, max_length=20)
    lots: list[QuotedLot] = Field(default_factory=list, max_length=300)
    companies: list[QuotedCompany] = Field(default_factory=list, max_length=12)
    distribution: Quoted | None = None


class NoticeExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notice_type: NoticeType = "unclear"
    notice_type_quote: str | None = Field(default=None, max_length=MAX_QUOTE)
    scope: Scope = "unclear"
    scope_quote: str | None = Field(default=None, max_length=MAX_QUOTE)
    products: list[ExtractedProduct] = Field(default_factory=list, max_length=25)


class Rejected(BaseModel):
    path: str
    claimed: str
    reason: str


class VerifiedExtraction(BaseModel):
    extraction: NoticeExtraction
    rejected: list[Rejected] = Field(default_factory=list)


def _grounded(source: str, value: str, quote: str) -> str | None:
    """None when grounded, else the reason it is not."""
    if not contains(source, quote):
        return "The quote does not occur in the source text."
    if not contains(quote, value):
        return "The value does not occur in its quote."
    return None


def verify(extraction: NoticeExtraction, source: str) -> VerifiedExtraction:
    rejected: list[Rejected] = []

    def keep(path: str, item: Quoted | None) -> Quoted | None:
        if item is None:
            return None
        reason = _grounded(source, item.value, item.quote)
        if reason:
            rejected.append(Rejected(path=path, claimed=item.value, reason=reason))
            return None
        return item

    def keep_all(path: str, items: list[Quoted]) -> list[Quoted]:
        return [
            kept for index, item in enumerate(items) if (kept := keep(f"{path}[{index}]", item))
        ]

    products: list[ExtractedProduct] = []
    for index, product in enumerate(extraction.products):
        at = f"products[{index}]"
        name = keep(f"{at}.name", product.name)
        if name is None:
            continue
        lots = []
        for number, lot in enumerate(product.lots):
            reason = _grounded(source, lot.lot, lot.quote)
            if reason is None and normalize_lot(lot.lot) is None:
                reason = "The value is not a plausible lot or batch code."
            if reason is None and lot.expiry and not contains(lot.quote, lot.expiry):
                lot = lot.model_copy(update={"expiry": None})
            if reason:
                rejected.append(
                    Rejected(path=f"{at}.lots[{number}]", claimed=lot.lot, reason=reason)
                )
            else:
                lots.append(lot)
        companies = []
        for number, company in enumerate(product.companies):
            reason = _grounded(source, company.name, company.quote)
            if reason:
                rejected.append(
                    Rejected(path=f"{at}.companies[{number}]", claimed=company.name, reason=reason)
                )
            else:
                companies.append(company)
        products.append(
            ExtractedProduct(
                name=name,
                generic_names=keep_all(f"{at}.generic_names", product.generic_names),
                strength=keep(f"{at}.strength", product.strength),
                dosage_form=keep(f"{at}.dosage_form", product.dosage_form),
                pack=keep(f"{at}.pack", product.pack),
                product_codes=keep_all(f"{at}.product_codes", product.product_codes),
                lots=lots,
                companies=companies,
                distribution=keep(f"{at}.distribution", product.distribution),
            )
        )

    # A classification without a grounded quote falls back to unclear.
    notice_type, notice_quote = extraction.notice_type, extraction.notice_type_quote
    if notice_type != "unclear" and not contains(source, notice_quote):
        rejected.append(
            Rejected(
                path="notice_type",
                claimed=notice_type,
                reason="No quote supports the kind of notice.",
            )
        )
        notice_type, notice_quote = "unclear", None
    scope, scope_quote = extraction.scope, extraction.scope_quote
    if scope != "unclear" and not contains(source, scope_quote):
        rejected.append(
            Rejected(path="scope", claimed=scope, reason="No quote supports the recall scope.")
        )
        scope, scope_quote = "unclear", None

    return VerifiedExtraction(
        extraction=NoticeExtraction(
            notice_type=notice_type,
            notice_type_quote=notice_quote,
            scope=scope,
            scope_quote=scope_quote,
            products=products,
        ),
        rejected=rejected,
    )
