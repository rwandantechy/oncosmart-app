"""Queries over the published regulator notices in the active snapshot."""

from __future__ import annotations

import csv
import io
from functools import lru_cache
from pathlib import Path
from typing import Any

from src.scrapers.oncology import OncologyMedicines
from src.scrapers.utils import normalize_drug_name

from ..core import rules, settings
from ..db import snapshot
from ..schemas.alerts import AlertFilters
from .glance import glance
from .source_links import map_official_source_urls, with_official_source_url

SEARCHABLE = "lower(coalesce(product_name, '') || ' ' || coalesce(reason, ''))"

ALL_COLUMNS = "SELECT * FROM alerts"

EVIDENCE_COLUMNS = (
    "SELECT record_id, source_org, source_country, product_name, publish_date, "
    "scraped_at, reason, source_id, source_url FROM alerts ORDER BY publish_date DESC"
)

REPORT_QUERY = (
    f"SELECT {', '.join(rules.REPORT_COLUMNS)} FROM alerts ORDER BY publish_date DESC, record_id"
)


@lru_cache(maxsize=4)
def _oncology_medicines(path: Path, modified_at: int) -> OncologyMedicines:
    return OncologyMedicines.load(path)


def _where(filters: AlertFilters, ingredient: str | None = None) -> tuple[str, list[Any]]:
    """Build the filter clause with bound parameters only."""
    clauses: list[str] = []
    params: list[Any] = []
    if filters.q:
        clauses.append(
            f"({SEARCHABLE} LIKE ? OR has_ingredient(product_name, ?))"
            if ingredient
            else f"{SEARCHABLE} LIKE ?"
        )
        params.append(f"%{filters.q.strip().lower()}%")
        if ingredient:
            params.append(ingredient)
    if filters.country:
        clauses.append("source_country = ?")
        params.append(filters.country)
    if filters.regulator:
        clauses.append("source_org = ?")
        params.append(filters.regulator)
    if filters.from_date:
        clauses.append("publish_date >= ?")
        params.append(filters.from_date)
    if filters.to_date:
        clauses.append("publish_date <= ?")
        params.append(filters.to_date)
    return (f" WHERE {' AND '.join(clauses)}" if clauses else ""), params


def search(filters: AlertFilters) -> dict[str, Any]:
    """One page of notices, newest publication first."""
    offset = (filters.page - 1) * filters.page_size
    with snapshot.connection() as db:
        ingredient = None
        if filters.q:
            path = settings.drugs_catalog_path()
            if path.is_file():
                medicines = _oncology_medicines(path, path.stat().st_mtime_ns)
                query = normalize_drug_name(filters.q)
                if query in medicines.ingredients:
                    db.create_function(
                        "has_ingredient", 2, medicines.contains_ingredient, deterministic=True
                    )
                    ingredient = query
        where, params = _where(filters, ingredient)
        total = db.execute(f"SELECT COUNT(*) FROM alerts{where}", params).fetchone()[0]
        found = db.execute(
            f"{ALL_COLUMNS}{where} ORDER BY publish_date DESC, record_id LIMIT ? OFFSET ?",
            [*params, filters.page_size, offset],
        ).fetchall()
    return {
        "items": [
            _with_glance(row) for row in map_official_source_urls([dict(row) for row in found])
        ],
        "total": total,
        "page": filters.page,
        "page_size": filters.page_size,
    }


def _with_glance(record: dict[str, Any]) -> dict[str, Any]:
    return {**record, "glance": glance(record)}


def get(record_id: str) -> dict[str, Any] | None:
    found = snapshot.row(f"{ALL_COLUMNS} WHERE record_id = ?", (record_id,))
    return _with_glance(with_official_source_url(found)) if found else None


def evidence() -> list[dict[str, Any]]:
    """Every record, trimmed to the fields the assistant is allowed to read."""
    return map_official_source_urls(snapshot.rows(EVIDENCE_COLUMNS))


def report_csv() -> str:
    """The full snapshot as CSV, with a header even when it is empty."""
    records = map_official_source_urls(snapshot.rows(REPORT_QUERY))
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(rules.REPORT_COLUMNS)
    writer.writerows([tuple(record.values()) for record in records])
    return output.getvalue()
