"""Link notices from different regulators that may concern the same product or lot.

Rules, strongest first. Every rule needs a shared active ingredient: lot codes
and firm names alone collide across unrelated products.

- lot: a lot code appears in both notices.
- company: a manufacturer or other named firm appears in both notices.

A shared ingredient alone is not a link: most cancer medicines are sold by
many firms. A link is a candidate for review. It never states that a product
or lot reached a market.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Literal, Mapping

from src.scrapers.eligibility import Eligibility, key

from .companies import Company, companies_from_text
from .lots import lots_from_text, normalize_lot
from .text import plain

LotSource = Literal["structured", "notice_text"]


@dataclass(frozen=True)
class NoticeFacts:
    record_id: str
    market: str
    source_org: str
    publish_date: str | None
    product_name: str
    ingredients: frozenset[str]
    lots: Mapping[str, LotSource] = field(default_factory=dict)
    companies: tuple[Company, ...] = ()

    @property
    def company_keys(self) -> frozenset[str]:
        return frozenset(company.key for company in self.companies)


@dataclass(frozen=True)
class Link:
    record_id: str
    market: str
    source_org: str
    publish_date: str | None
    product_name: str
    basis: tuple[str, ...]
    shared_ingredients: tuple[str, ...]
    shared_lots: tuple[str, ...]
    shared_companies: tuple[str, ...]
    lot_sources: Mapping[str, tuple[LotSource, LotSource]]
    same_market: bool


# The issuing regulator's jurisdiction. Not ``source_country``: collectors
# have stored the country of manufacture there (FDA rows marked "India").
JURISDICTIONS = {
    "FDA_US": "united states",
    "HEALTH_CANADA": "canada",
    "FDA_GH": "ghana",
    "NAFDAC_NG": "nigeria",
    "MHRA_UK": "united kingdom",
    "EMA_EU": "european union",
    "WHO": "global",
}


def market(record: Mapping) -> str:
    return JURISDICTIONS.get(str(record.get("source_id") or "")) or plain(
        record.get("source_country") or record.get("source_org") or ""
    )


def ingredients(matcher: Eligibility, names: Iterable[str]) -> frozenset[str]:
    found: set[str] = set()
    for name in names:
        if not name:
            continue
        for id in matcher.identify(name):
            found.update(matcher.ingredients.get(id, ()))
    return frozenset(found)


def facts(record: Mapping, matcher: Eligibility, affected: Mapping | None = None) -> NoticeFacts:
    """What one notice says, from reviewed structure first and its text second."""
    affected = affected or {}
    text = " ".join(str(record.get(name) or "") for name in ("product_name", "more_info", "reason"))
    names = [
        *(affected.get("generic_names") or []),
        affected.get("name") or "",
        record.get("product_name") or "",
        (record.get("more_info") or "").split(",", 1)[0],
    ]
    lots: dict[str, LotSource] = {}
    for batch in affected.get("batches") or []:
        code = normalize_lot(batch)
        if code:
            lots[code] = "structured"
    for code in lots_from_text(record.get("more_info")):
        lots.setdefault(code, "notice_text")
    # The snapshot's manufacturer column is free text of uneven quality, so it
    # is read only through the same labelled-role reader as the notice text.
    named = [*companies_from_text(text), *companies_from_text(record.get("manufacturer"))]
    unique = {(company.key, company.role): company for company in named}
    return NoticeFacts(
        record_id=str(record["record_id"]),
        market=market(record),
        source_org=str(record.get("source_org") or ""),
        publish_date=record.get("publish_date"),
        product_name=str(record.get("product_name") or ""),
        ingredients=ingredients(matcher, names),
        lots=lots,
        companies=tuple(unique.values()),
    )


def _shared_companies(left: frozenset[str], right: frozenset[str]) -> set[str]:
    """Exact keys, or one name that extends the other word by word.

    Notices often run a firm's town into its name ("Par Pharmaceutical
    Chestnut Ridge"). A word-prefix match catches that when the shorter name
    has two words, or one distinctive word of six letters or more, so firms
    that only share a short first word stay apart.
    """
    shared = set(left & right)
    for a in left:
        for b in right:
            short, long = sorted((a.split(), b.split()), key=len)
            distinctive = len(short) >= 2 or (len(short) == 1 and len(short[0]) >= 6)
            if distinctive and long[: len(short)] == short:
                shared.add(" ".join(short))
    return shared


def links(target: NoticeFacts, others: Iterable[NoticeFacts]) -> list[Link]:
    found = []
    for other in others:
        if other.record_id == target.record_id:
            continue
        common = target.ingredients & other.ingredients
        if not common:
            continue
        lots = sorted(set(target.lots) & set(other.lots))
        companies = sorted(_shared_companies(target.company_keys, other.company_keys))
        basis = tuple(name for name, values in (("lot", lots), ("company", companies)) if values)
        if not basis:
            continue
        found.append(
            Link(
                record_id=other.record_id,
                market=other.market,
                source_org=other.source_org,
                publish_date=other.publish_date,
                product_name=other.product_name,
                basis=basis,
                shared_ingredients=tuple(sorted(common)),
                shared_lots=tuple(lots),
                shared_companies=tuple(companies),
                lot_sources={code: (target.lots[code], other.lots[code]) for code in lots},
                same_market=bool(target.market) and target.market == other.market,
            )
        )
    order = {"lot": 0, "company": 1}
    return sorted(
        found,
        key=lambda link: (
            link.same_market,
            min(order[name] for name in link.basis),
            -len(link.shared_lots),
            link.publish_date or "",
        ),
    )


def lot_lookup(code: str, notices: Iterable[NoticeFacts]) -> list[NoticeFacts]:
    """Every notice that names this lot code, for a person holding a pack."""
    wanted = normalize_lot(code)
    return [notice for notice in notices if wanted and wanted in notice.lots]


__all__ = ["Link", "NoticeFacts", "facts", "ingredients", "key", "links", "lot_lookup", "market"]
