"""Read the public country reference data independently of regulator coverage."""

import logging
import re
from functools import lru_cache
from time import monotonic

import requests

WORLD_BANK_API = "https://api.worldbank.org/v2/country"
CATALOG_REFRESH_SECONDS = 3600
logger = logging.getLogger(__name__)


@lru_cache(maxsize=2)
def _catalog(refresh_window: int) -> tuple[dict[str, str], ...]:
    try:
        response = requests.get(
            WORLD_BANK_API, params={"format": "json", "per_page": 400}, timeout=(2, 3),
        )
        response.raise_for_status()
        metadata, rows = response.json()
        if metadata["pages"] != 1 or not isinstance(rows, list):
            raise ValueError("Incomplete country API response")
    except (requests.RequestException, ValueError, TypeError, KeyError):
        logger.warning("The public country catalog was unavailable")
        return ()

    countries = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        region = row.get("region")
        region_id = region.get("id") if isinstance(region, dict) else None
        code = row.get("iso2Code")
        name = row.get("name")
        if (
            isinstance(region_id, str)
            and region_id not in ("", "NA")
            and isinstance(code, str)
            and re.fullmatch(r"[A-Z]{2}", code)
            and isinstance(name, str)
            and name.strip()
        ):
            countries[code] = {"code": code, "name": name.strip()}
    return tuple(sorted(countries.values(), key=lambda item: item["name"].casefold()))


def country_catalog() -> tuple[dict[str, str], ...]:
    return _catalog(int(monotonic()) // CATALOG_REFRESH_SECONDS)
