"""Evidence-backed eligibility for an affected product, separate from search."""

from __future__ import annotations

import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

from .oncology import BRAND_LABEL, CATALOG_PATH, MIXED_CASE_REGIMENS, _ingredients, _inn
from .utils import normalize_drug_name

Status = Literal["eligible", "conditional", "excluded"]

DOSE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|µg|units?|mbq|mci|%)\b", re.I)
FORM = re.compile(
    r"\s+(?:(?:for|usp|oral|topical|intravenous|intramuscular|intravitreal|ophthalmic|otic|"
    r"sterile|extended.release|pre.filled|soft|film.coated|single.use|multidose)\s+)*"
    r"(?:tablets?|capsules?|injections?|implants?|solution|suspension|cream|gel|syrup|"
    r"inhalers?|eye drops|ointment|powder|vials?|infusion|intravenous|topical)\b.*$",
    re.I,
)
TREATMENT_ROUTES = {
    "topical": re.compile(r"\b(?:topical|cream|gel|ointment|cutaneous)\b", re.I),
    "ophthalmic": re.compile(r"\b(?:ophthalmic|eye drops?|intraocular)\b", re.I),
    "intravitreal": re.compile(r"\bintravitreal\b", re.I),
    "otic": re.compile(r"\botic\b", re.I),
    "oral": re.compile(r"\b(?:oral|tablets?|capsules?)\b", re.I),
    "systemic": re.compile(r"\b(?:intravenous|infusion|parenteral|injections?|i\.v\.)\b", re.I),
}
NON_MEDICINE = re.compile(r"\b(?:mouthwash|toothpaste|prep pads?|hand soap|nicotine gum)\b", re.I)
ALLERGY_PRODUCTS = re.compile(
    r"^(?:allergy vaccin(?:e|es)|allergen immunotherapy|"
    r"vacunas? (?:individualizadas? )?(?:de|para la) alergia)\b",
    re.I,
)


class AffectedProduct(BaseModel):
    """Identity and pack evidence for one product in an official notice."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=6000)
    source_url: str = Field(max_length=2500)
    generic_names: list[str] = Field(default_factory=list, max_length=25)
    batches: list[str] = Field(default_factory=list, max_length=300)
    source_key: str | None = Field(default=None, max_length=500)

    @field_validator("source_url")
    @classmethod
    def official_url(cls, value: str) -> str:
        HttpUrl(value)
        return value


@dataclass(frozen=True)
class Decision:
    status: Status
    reason: str
    ingredients: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    scope_unclear: bool = False


def key(text: str) -> str:
    return normalize_drug_name(
        unicodedata.normalize("NFKC", text).translate(
            str.maketrans({"–": "-", "—": "-", "’": "'", "‑": "-"})
        )
    )


def product_keys(name: str) -> tuple[str, ...]:
    # Only the affected product field comes here. Parenthetic substitutes are
    # not accepted; use a regulator's separately structured generic field.
    product = re.sub(r"\s+USP\b.*$", "", name.split(",", 1)[0], flags=re.I).strip()
    front = DOSE.split(product, maxsplit=1)[0].strip()
    forms = FORM.sub("", front)
    without_parenthesis = re.sub(r"\s*\([^()]*\)\s*$", "", forms)
    return tuple(
        dict.fromkeys(filter(None, (key(name), key(front), key(forms), key(without_parenthesis))))
    )


class Eligibility:
    def __init__(self, catalog: list[dict]):
        self.entries = {entry["id"]: entry for entry in catalog}
        self.aliases: dict[str, set[str]] = defaultdict(set)
        self.ingredients: dict[str, tuple[str, ...]] = {}
        self.denied_names: dict[str, str] = {}
        for entry in catalog:
            id = entry["id"]
            name = entry["name"]
            if name.isupper() or name in MIXED_CASE_REGIMENS:
                continue
            brand = BRAND_LABEL.fullmatch(name)
            generic = brand[2] if brand else name
            target = entry.get("eligibility_ingredients") or [
                _inn(part) for part in _ingredients(generic)
            ]
            self.ingredients[id] = tuple(sorted(set(target)))
            for label in (name, *entry.get("aliases", []), *entry.get("verified_aliases", [])):
                parsed = BRAND_LABEL.fullmatch(label)
                values = [label]
                if parsed:
                    values.extend(parsed.groups())
                for value in values:
                    if value:
                        self.aliases[key(value)].add(id)
            # Derive only whole names from curated source labels. Never strip a
            # new biological suffix from a value encountered in a notice.
            if len(target) == 1 and target[0] not in {"talc", "il-2"}:
                self.aliases[key(target[0])].add(id)
            for label in entry.get("oncology_eligibility", {}).get("deny_names", []):
                self.denied_names[key(label)] = id

    def identify(self, name: str) -> set[str]:
        return next(
            (self.aliases[value] for value in product_keys(name) if value in self.aliases), set()
        )

    def classify(self, affected: AffectedProduct | None) -> Decision:
        if not affected:
            return Decision("conditional", "Add affected-product evidence from the regulator.")
        name = affected.name
        if NON_MEDICINE.search(name):
            return Decision(
                "excluded", "The affected product is outside the medicinal cancer treatment scope."
            )
        forms = {route for route, pattern in TREATMENT_ROUTES.items() if pattern.search(name)}
        denied = next(
            (
                self.denied_names[value]
                for value in product_keys(name)
                if value in self.denied_names
            ),
            None,
        )
        if denied:
            return self._decision(
                denied,
                "excluded",
                "The named presentation has no established direct cancer indication.",
            )
        ids = self.identify(name)
        generics = set()
        unmatched_generic = False
        for generic in affected.generic_names:
            found = self.identify(generic)
            unmatched_generic |= not found
            generics.update(found)
        if not ids and not generics and not unmatched_generic and ALLERGY_PRODUCTS.match(name.strip()):
            return Decision("excluded", "The regulator names an allergy treatment.")
        # Competing readouts are evidence to hold, never permission to publish.
        if (unmatched_generic and (ids or generics)) or (ids and generics and not self._consistent(ids, generics)):
            return Decision(
                "conditional",
                "The product name and reported active ingredients need reconciliation.",
            )
        candidates = ids or generics
        if not candidates:
            return Decision(
                "conditional", "No exact verified identity was found for the affected product.",
                scope_unclear=True,
            )
        decisions = [self._classify(id, name, forms) for id in sorted(candidates)]
        if len(set(decisions)) == 1:
            return decisions[0]
        if len({(d.status, d.ingredients) for d in decisions}) == 1:
            return decisions[0]
        return Decision("conditional", "The name matches more than one medicine or presentation.")

    def _consistent(self, ids: set[str], generics: set[str]) -> bool:
        names = {self.ingredients[id] for id in ids}
        components = {part for id in generics for part in self.ingredients[id]}
        return any(
            set(group) == components or all(self.ingredients[id] in names for id in generics)
            for group in names
        )

    def _classify(self, id: str, name: str, forms: set[str]) -> Decision:
        rule = self.entries[id].get("oncology_eligibility") or {}
        if forms.intersection(rule.get("deny_routes", [])):
            return self._decision(
                id,
                "excluded",
                "The affected route or formulation is outside direct cancer treatment.",
            )
        required = set(rule.get("require_routes", []))
        if required and not (
            required & forms or set(product_keys(name)) & set(rule.get("allow_names", []))
        ):
            return self._decision(
                id, "conditional", "The oncology presentation or route needs confirmation."
            )
        return self._decision(
            id,
            rule.get("status", "conditional"),
            rule.get("reason", "Direct anticancer use has not been verified in the catalogue."),
        )

    def _decision(self, id: str, status: Status, reason: str) -> Decision:
        entry = self.entries[id]
        evidence = tuple(entry.get("oncology_eligibility", {}).get("evidence", []))
        return Decision(status, reason, self.ingredients[id], evidence)


@lru_cache(maxsize=4)
def _load(path: Path, modified_at: int) -> Eligibility:
    return Eligibility(json.loads(path.read_text(encoding="utf-8")))


def load_eligibility(path: Path = CATALOG_PATH) -> Eligibility:
    return _load(path, path.stat().st_mtime_ns)


def publication_decision(record: Mapping, path: Path = CATALOG_PATH) -> Decision:
    # The evidence and displayed identity must agree. An editable title or
    # reason alone cannot make a pending product eligible.
    affected = record.get("affected_product")
    if not affected:
        return Decision("conditional", "Add affected-product evidence from the regulator.")
    product = AffectedProduct.model_validate(affected)
    if (
        not record.get("source_url")
        or HttpUrl(product.source_url).host != HttpUrl(record["source_url"]).host
    ):
        return Decision(
            "conditional", "Affected-product evidence must come from the original regulator."
        )
    matcher = load_eligibility(path)
    decision = matcher.classify(product)
    if decision.status == "eligible" and key(record.get("product_name") or "") != key(product.name):
        named = matcher.identify(record.get("product_name") or "")
        if not named or any(matcher.ingredients[id] != decision.ingredients for id in named):
            return Decision(
                "conditional", "The display name does not agree with the affected product."
            )
    return decision
