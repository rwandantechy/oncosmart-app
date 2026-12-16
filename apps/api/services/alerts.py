"""Queries over the published regulator notices stored in MongoDB."""

from __future__ import annotations

import csv
import io
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from src.scrapers.oncology import OncologyMedicines
from src.scrapers.utils import normalize_drug_name

from ..core import rules, settings
from ..db import catalogue
from ..schemas.alerts import AlertFilters
from .source_links import map_official_source_urls, with_official_source_url

EVIDENCE_FIELDS = (
    "record_id", "source_org", "source_country", "product_name", "publish_date",
    "scraped_at", "reason", "source_id", "source_url",
)


@lru_cache(maxsize=4)
def _oncology_medicines(path: Path, modified_at: int) -> OncologyMedicines:
    return OncologyMedicines.load(path)


def search(filters: AlertFilters) -> dict[str, Any]:
    """One page of notices, newest publication first."""
    offset = (filters.page - 1) * filters.page_size
    criteria = {}
    if filters.country:
        criteria["source_country"] = filters.country
    if filters.regulator:
        criteria["source_org"] = filters.regulator
    dates = {}
    if filters.from_date:
        dates["$gte"] = filters.from_date
    if filters.to_date:
        dates["$lte"] = filters.to_date
    if dates:
        criteria["publish_date"] = dates
    term = (filters.q or "").strip()
    if term:
        matching = {"$regexMatch": {
            "input": {"$concat": [
                {"$ifNull": ["$product_name", ""]}, " ", {"$ifNull": ["$reason", ""]},
            ]},
            "regex": re.escape(term),
            "options": "i",
        }}
        path = settings.drugs_catalog_path()
        ingredient = normalize_drug_name(term)
        medicines = _oncology_medicines(path, path.stat().st_mtime_ns) if path.is_file() else None
        if medicines and ingredient in medicines.ingredients:
            names = catalogue.aggregate(
                {"$match": criteria}, {"$group": {"_id": "$product_name"}},
            )
            aliases = [row["_id"] for row in names
                       if row["_id"] and medicines.contains_ingredient(row["_id"], ingredient)]
            matching = {"$or": [matching, {"$in": ["$product_name", aliases]}]}
        criteria["$expr"] = matching
    result = next(catalogue.aggregate(
        {"$match": criteria},
        {"$facet": {
            "items": [
                {"$sort": {"publish_date": -1, "record_id": 1}},
                {"$skip": offset}, {"$limit": filters.page_size},
            ],
            "count": [{"$count": "total"}],
        }},
    ))
    return {
        "items": map_official_source_urls(result["items"]),
        "total": result["count"][0]["total"] if result["count"] else 0,
        "page": filters.page,
        "page_size": filters.page_size,
    }


def get(record_id: str) -> dict[str, Any] | None:
    found = catalogue.records(record_id=record_id)
    return with_official_source_url(found[0]) if found else None


def evidence() -> list[dict[str, Any]]:
    """Every record, trimmed to the fields the assistant is allowed to read."""
    return map_official_source_urls(catalogue.records(fields=EVIDENCE_FIELDS))


def report_csv() -> str:
    """The public catalogue as CSV, with a header even when it is empty."""
    records = map_official_source_urls(catalogue.records(fields=rules.REPORT_COLUMNS))
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(rules.REPORT_COLUMNS)
    writer.writerows([tuple(record.get(field) for field in rules.REPORT_COLUMNS) for record in records])
    return output.getvalue()
