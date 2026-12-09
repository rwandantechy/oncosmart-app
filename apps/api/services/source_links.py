"""Rewrite machine JSON endpoints to doctor-readable regulator HTML pages."""

from __future__ import annotations

import re
from typing import Any, Mapping, MutableMapping
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from src.scrapers.config import FDA_US
from src.scrapers.utils import fda_enforcement_html_url, normalize_source_url

FDA_DRUG_RECALL_PATTERN = r"D-[0-9]{4}-[0-9]{4}"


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
        if re.fullmatch(FDA_DRUG_RECALL_PATTERN, recall_number):
            return recall_number, fda_recall_data_url(recall_number)
        event_id = params.get("Event", [""])[0]
        if re.fullmatch(r"[0-9]+", event_id):
            query = urlencode({"search": f"event_id:{event_id}"})
            return None, f"https://api.fda.gov/drug/enforcement.json?{query}"
    return None, None


def fda_recall_data_url(recall_number: str) -> str:
    query = urlencode({"search": f'recall_number:"{recall_number}"'})
    return f'{FDA_US["api_endpoint"]}?{query}'


def resolve_fda_recall_event(recall_number: str) -> str | None:
    """Resolve a stored FDA product recall number when its link is opened."""
    try:
        response = requests.get(fda_recall_data_url(recall_number), timeout=3)
        response.raise_for_status()
        results = response.json()["results"]
    except (requests.RequestException, KeyError, ValueError, TypeError):
        return None

    if not isinstance(results, list):
        return None
    for record in results:
        if isinstance(record, dict) and record.get("recall_number") == recall_number:
            event_id = str(record.get("event_id", ""))
            if re.fullmatch(r"[0-9]+", event_id):
                return fda_enforcement_html_url(event_id=event_id)
    return None
