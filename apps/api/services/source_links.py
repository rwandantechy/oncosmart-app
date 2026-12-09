"""Rewrite machine JSON endpoints to doctor-readable regulator HTML pages."""

from __future__ import annotations

import re
from typing import Any, Mapping, MutableMapping
from urllib.parse import parse_qs, urlencode, urlsplit

from src.scrapers.utils import normalize_source_url


def with_official_source_url(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``record`` with ``source_url`` normalized when present."""

    payload = dict(record)
    if "source_url" in payload:
        payload["source_url"] = normalize_source_url(
            payload.get("source_id"),
            payload.get("source_url"),
        )
    return payload


def map_official_source_urls(records: list[MutableMapping[str, Any]] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [with_official_source_url(record) for record in records]


def fda_enforcement_record(source_id: str | None, source_url: str | None) -> tuple[str | None, str | None]:
    if source_id != "FDA_US" or not source_url:
        return None, None

    try:
        address = urlsplit(source_url)
    except ValueError:
        return None, None
    params = parse_qs(address.query)
    if address.hostname == "www.accessdata.fda.gov" and address.path == "/scripts/ires/index.cfm":
        recall_number = params.get("Product", [""])[0]
        if re.fullmatch(r"D-\d{4}-\d{4}", recall_number):
            query = urlencode({"search": f'recall_number:"{recall_number}"'})
            return recall_number, f"https://api.fda.gov/drug/enforcement.json?{query}"
        event_id = params.get("Event", [""])[0]
        if re.fullmatch(r"[0-9]+", event_id):
            query = urlencode({"search": f"event_id:{event_id}"})
            return None, f"https://api.fda.gov/drug/enforcement.json?{query}"
    return None, None
