"""Evidence that reviewers can inspect before publishing a notice."""

import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from src.scrapers.oncology import OncologyMedicines

from ..core.settings import drugs_catalog_path


@lru_cache(maxsize=1)
def _catalog(path: Path, modified_at: int) -> OncologyMedicines:
    return OncologyMedicines.load(path)


def _fda_record(source_id: str | None, source_url: str | None) -> tuple[str | None, str | None]:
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


def with_review_evidence(item: dict) -> dict:
    match = None
    if item.get("product_name"):
        path = drugs_catalog_path()
        try:
            match = _catalog(path, path.stat().st_mtime_ns).match(item["product_name"])
        except (OSError, ValueError, KeyError, TypeError):
            # The source notice remains available when catalog data is missing.
            pass

    recall_number, fallback_url = _fda_record(item.get("source_id"), item.get("source_url"))
    return {
        **item,
        "catalog_match": match.label if match else None,
        "matched_inns": list(match.ingredients) if match else [],
        "source_recall_number": recall_number,
        "source_fallback_url": fallback_url,
    }
