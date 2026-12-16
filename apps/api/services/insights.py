"""Public catalogue analysis behind the research workspace."""

from __future__ import annotations

from collections import Counter
from typing import Any, Optional
import re

from ..core import content, rules, settings
from ..db import catalogue, mongo
from . import publication

def publication_range(records: list[dict[str, Any]]) -> tuple[Optional[str], Optional[str]]:
    """Earliest and latest publication date present in the given records."""
    dates = [record["publish_date"] for record in records if record.get("publish_date")]
    return min(dates, default=None), max(dates, default=None)


def dataset() -> dict[str, Any] | None:
    """Historical import provenance and the current public catalogue."""
    seed = mongo.collection(settings.SNAPSHOTS_COLLECTION).find_one(
        {"status": "active"}, sort=[("imported_at", -1)],
    )
    totals = summary()
    if not seed and not totals["total"]:
        return None
    metadata = {key: value for key, value in (seed or {}).items() if key != "_id"}
    metadata["version_id"] = (seed or {}).get("_id", "mongodb")
    monitored = bool(publication.source_runs().find_one({"last_success_at": {"$ne": None}}))
    return {
        **metadata,
        "row_count": totals["total"],
        "source_min_date": totals["earliest_publication"],
        "source_max_date": totals["latest_publication"],
        "latest_scraped_at": totals["latest_collection"],
        "availability_status": content.AVAILABILITY["available"],
        "freshness_status": "source collection recorded" if monitored else content.DATASET["freshness_status"],
        "collection_status": "See source coverage for the latest collection results." if monitored else (
            content.DATASET["collection_recorded"] if totals["latest_collection"] else content.DATASET["collection_missing"]
        ),
        "is_currently_monitored": monitored,
        "label": "Published notices on file" if monitored else content.DATASET["label"],
        "source_country_label": content.DATASET["source_country_label"],
    }


def summary() -> dict[str, Any]:
    records = catalogue.records(fields=("source_org", "source_country", "publish_date", "scraped_at"))
    earliest, latest = publication_range(records)
    return {
        "total": len(records),
        "regulators": len({row["source_org"] for row in records if row.get("source_org") is not None}),
        "countries": len({row["source_country"] for row in records if row.get("source_country") is not None}),
        "earliest_publication": earliest,
        "latest_publication": latest,
        "latest_collection": max((row["scraped_at"] for row in records if row.get("scraped_at")), default=None),
    }


def sources() -> list[dict[str, Any]]:
    counts = Counter((row.get("source_org"), row.get("source_country"))
                     for row in catalogue.records(fields=("source_org", "source_country")))
    return [{"reporting_regulator": regulator, "country_in_source_record": country, "records": count}
            for (regulator, country), count in counts.most_common()]


def country_counts() -> list[dict[str, Any]]:
    """Country values named in notices, for map and public geography filters."""
    counts = Counter(row["source_country"] for row in catalogue.records(fields=("source_country",))
                     if (row.get("source_country") or "").strip())
    return [{"country": country, "records": count} for country, count in counts.most_common()]


def timeline() -> dict[str, Any]:
    counts = Counter(row["publish_date"][:7] for row in catalogue.records(fields=("publish_date",))
                     if row.get("publish_date") is not None)
    items = [{"month": month, "records": count} for month, count in sorted(counts.items())]
    return {
        "items": items,
        "date_basis": content.INSIGHTS["timeline_date_basis"],
        "records_in_full_range": sum(item["records"] for item in items),
        "range_start": items[0]["month"] if items else None,
        "range_end": items[-1]["month"] if items else None,
    }


def completeness() -> list[dict[str, Any]]:
    """How many records carry each field, and how many carry a usable value."""
    records = catalogue.records(fields=rules.COMPLETENESS_FIELDS)
    results = []
    for field in rules.COMPLETENESS_FIELDS:
        values = [row[field] for row in records if (row.get(field) or "").strip()]
        valid = sum(bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)) for value in values) if field == rules.DATE_FIELD else len(values)
        results.append({"field": field, "present": len(values), "valid": valid, "total": len(records)})
    return results


def research_brief() -> dict[str, Any]:
    """Keyword-grouped notice counts, frequent products, and publication years."""
    records = catalogue.records(fields=("product_name", "reason", "publish_date", "source_org"))
    earliest, latest = publication_range(records)

    categories = {name: 0 for name, _ in rules.NOTICE_CATEGORIES}
    categories[rules.UNCLASSIFIED_CATEGORY] = 0
    products: Counter[str] = Counter()
    years: Counter[str] = Counter()
    for record in records:
        categories[rules.categorise_notice(record.get("reason") or "")] += 1
        products[(record.get("product_name") or content.MISSING["value"]).strip()] += 1
        date = record.get("publish_date") or ""
        if len(date) >= 4 and date[:4].isdigit():
            years[date[:4]] += 1

    return {
        "scope": {
            "records": len(records),
            "date_basis": content.INSIGHTS["research_date_basis"],
            "earliest": earliest,
            "latest": latest,
        },
        "notice_categories": [
            {"category": category, "records": count} for category, count in categories.items()
        ],
        "top_products": [
            {"product": product, "records": count}
            for product, count in sorted(products.items(), key=lambda item: (-item[1], item[0]))[
                : settings.TOP_PRODUCTS_LIMIT
            ]
        ],
        "publication_years": [{"year": year, "records": years[year]} for year in sorted(years)],
        "method_note": content.INSIGHTS["method_note"],
    }
