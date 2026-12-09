"""Match oncology notices to the active ingredients in the NCI drug catalog."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .utils import _looks_non_oncology_product, normalize_drug_name

CATALOG_PATH = Path(__file__).resolve().parents[1] / "data" / "nci_oncology_drugs_catalog.json"

# NCI includes treatment regimens in the same list as individually marketed drugs.
MIXED_CASE_REGIMENS = {"BuMel", "Hyper-CVAD", "VeIP"}
BRAND_LABEL = re.compile(r"^([^()]+?)\s*\(([^()]+)\)\s*$")
INGREDIENT_SEPARATOR = re.compile(r",\s*and\s+|\s+and\s+|,\s+", re.I)
FORM_SUFFIX = re.compile(
    r"(?:(?: |-)(?:acetate|bromide|camsylate|citrate|dihydrate|dihydrochloride|"
    r"dimaleate|dimethyl sulfoxide|dimesylate|disodium|ditosylate|fumarate|hydrate|"
    r"hydrobromide|hydrochloride|malate|maleate|mesylate|monohydrate|olamine|pamoate|"
    r"phosphate|potassium|s-malate|sodium|succinate|sulfate|tartrate|tosylate|"
    r"albumin-stabilized nanoparticle formulation|implant|injection|"
    r"intravesical solution|intravesical system|liposome|topical))+$"
)

# International names where the NCI label uses a US name or a biological modifier.
INN_OVERRIDES = {
    "ado-trastuzumab emtansine": "trastuzumab emtansine",
    "fam-trastuzumab deruxtecan": "trastuzumab deruxtecan",
    "hydroxyurea": "hydroxycarbamide",
    "leuprolide": "leuprorelin",
}
# Market-specific aliases verified against the regulator's product information.
REGULATOR_LABELS = {
    "Caelyx": "Doxorubicin",
    "Glivec": "Imatinib",
    "Phesgo": "Pertuzumab and Trastuzumab",
}


def _ingredients(name: str) -> list[str]:
    # The catalog has one comma before the descriptive word "recombinant".
    name = re.sub(r",\s*recombinant\b", "", name, flags=re.I)
    return [normalize_drug_name(part) for part in INGREDIENT_SEPARATOR.split(name)]


def _inn(ingredient: str) -> str:
    # US biological product names may have a four-letter suffix.
    base = re.sub(r"-[a-z]{4}$", "", ingredient)
    base = FORM_SUFFIX.sub("", base)
    return INN_OVERRIDES.get(base, base)


class OncologyMedicines:
    def __init__(self, catalog: list[dict], *, include_verified_aliases: bool = True):
        aliases = defaultdict(set)
        labels = [
            label for entry in catalog for label in [entry["name"], *entry.get("aliases", [])]
        ]
        for label in labels:
            if label.isupper() or label in MIXED_CASE_REGIMENS:
                continue
            brand = BRAND_LABEL.fullmatch(label)
            if brand:
                self._index(aliases, brand[2], brand[1])
            else:
                self._index(aliases, label)
        for entry in catalog:
            brand = BRAND_LABEL.fullmatch(entry["name"])
            ingredients = entry.get("eligibility_ingredients") or [
                _inn(part) for part in _ingredients(brand[2] if brand else entry["name"])
            ]
            for alias in entry.get("verified_aliases", []) if include_verified_aliases else ():
                aliases[normalize_drug_name(alias)].update(ingredients)
        for brand_name, ingredients in REGULATOR_LABELS.items():
            aliases[normalize_drug_name(brand_name)] = set(_ingredients(ingredients))

        self.aliases = dict(aliases)
        self.ingredients = frozenset(inn for ingredients in aliases.values() for inn in ingredients)
        if not self.aliases:
            raise ValueError("The oncology catalog has no active ingredient names.")
        names = sorted(self.aliases, key=lambda name: (-len(name), name))
        self.pattern = re.compile(
            r"(?<![a-z0-9])(?:" + "|".join(map(re.escape, names)) + r")(?![a-z0-9])"
        )

    @staticmethod
    def _index(aliases: dict[str, set[str]], label: str, brand: str | None = None) -> None:
        # The documented product label still matches with salts or biosimilar suffixes.
        ingredients = {name: _inn(name) for name in _ingredients(label)}
        for name, inn in ingredients.items():
            # Talc alone can mean cosmetic powder. Here only medicinal grade qualifies.
            if inn == "talc":
                aliases["sterile talc"].add(inn)
                continue
            aliases[name].add(inn)
            aliases[inn].add(inn)
        if brand:
            aliases[normalize_drug_name(brand)].update(ingredients.values())

    @classmethod
    def load(cls, path: Path = CATALOG_PATH, **options) -> OncologyMedicines:
        with path.open(encoding="utf-8") as handle:
            return cls(json.load(handle), **options)

    def match(self, text: str | None) -> MedicineMatch | None:
        if not text or _looks_non_oncology_product(text):
            return None
        match = self.pattern.search(normalize_drug_name(text))
        if match is None:
            return None
        return MedicineMatch(match[0].capitalize(), tuple(sorted(self.aliases[match[0]])))

    def contains_ingredient(self, text: str | None, ingredient: str) -> bool:
        if not text or _looks_non_oncology_product(text):
            return False
        return any(
            ingredient in self.aliases[match[0]]
            for match in self.pattern.finditer(normalize_drug_name(text))
        )


@dataclass(frozen=True)
class MedicineMatch:
    label: str
    ingredients: tuple[str, ...]
