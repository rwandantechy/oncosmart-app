"""Scraper for US FDA recalls and safety alerts."""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import List

import requests

from scrapers.config import FDA_US
from src.database import upsert_df
from src.models import DrugAlert

from .base import BaseScraper
from .utils import _looks_non_oncology_product, fda_enforcement_html_url, parse_date


class FDAUSAScraper(BaseScraper):
    """Scraper for the US FDA recalls/alerts DataTables listing."""

    def __init__(self, start_date: datetime = None) -> None:
        """Initialize scraper with configuration and optional start date filter."""
        if start_date is not None and start_date.tzinfo is None:
            start_date = start_date.replace(tzinfo=timezone.utc)

        super().__init__(
            start_date=start_date,
        )
        self.cfg = FDA_US
        self.source_id = self.cfg["source_id"]
        self.source_org = self.cfg["source_org"]

    def _openfda_date_range(self, start_dt: datetime, end_dt: datetime) -> str:
        """Get the correct syntax of the date to use in the query."""

        return f"[{start_dt:%Y%m%d} TO {end_dt:%Y%m%d}]"

    def _get_manufacturer(self, text: str):
        """Parse the manufacturer from the descripition field."""

        pattern = r"(?:Manufactur(?:ed|e)?\s+by|Mfg|Mfd)\s*:?\s*([^,]+)"
        manufacturer_match = re.search(pattern, text, re.IGNORECASE)
        if manufacturer_match:
            manufacture_match = re.sub(
                r"^\s*by\s*:?\s*", "", manufacturer_match.group(1), flags=re.IGNORECASE
            ).strip()
            return manufacture_match
        return None

    def _get_distributor(self, text: str):
        """Parse the distributor from the descripition field."""

        pattern = (
            r"(?:"
            r"Distribut(?:ed|e)?\s+by"
            r"|Distrib\s+by"
            r"|Dist\s+by"
            r"|Distributor"
            r"|Distributed"
            r")\s*:?\s*([^,]+)"
        )
        distributor_match = re.search(pattern, text, re.IGNORECASE)
        return distributor_match.group(1).strip() if distributor_match else None

    def _official_html_url(self, record: dict) -> str:
        """Prefer the official FDA Enforcement Report HTML page over openFDA JSON."""

        return fda_enforcement_html_url(
            event_id=record.get("event_id"),
            recall_number=record.get("recall_number"),
        )

    def _fetch_all_openfda(
        self,
        endpoint: str,
        params: dict,
        *,
        page_size: int = 1000,
        pause_s: float = 0.1,
    ):
        """Paginate openFDA results using skip/limit."""

        page_size = min(page_size, 1000)  # openFDA max limit
        skip = 0
        out = []

        while True:
            page_params = dict(params)
            page_params["limit"] = page_size
            page_params["skip"] = skip

            resp = requests.get(endpoint, params=page_params, timeout=30)
            data = resp.json()

            results = data.get("results", [])
            if not results:
                break

            out.extend(results)

            total = data.get("meta", {}).get("results", {}).get("total")
            skip += page_size

            # Stop once we have everything (when total is provided)
            if total is not None and len(out) >= total:
                break

            # Be polite to the API (especially without an API key)
            if pause_s:
                time.sleep(pause_s)

            # openFDA skip has a max of 25000
            if skip > 25000:
                raise RuntimeError("Reached openFDA skip limit (25000).")

        return out

    def standardize(self, upload_to_db: bool = False) -> List[DrugAlert]:
        """Call FDA API endpoint to fetch recalls, return DrugAlerts."""

        results = []

        params = {
            "search": f"report_date:{self._openfda_date_range(self.start_date, datetime.now())} AND product_type:Drugs",  # noqa: E501
            "limit": 1000,
        }

        data = self._fetch_all_openfda(self.cfg["api_endpoint"], params)

        for record in data:
            description = record["product_description"]
            product_name = description.split(",")[0]
            manufacturer = self._get_manufacturer(description)
            distributor = self._get_distributor(description)
            # Match against the full leading phrase so descriptors like "Sterile"
            # are skipped and a later oncology token (e.g. Talc) can still hit.
            drug_name = self.get_nci_name(product_name)

            if not drug_name and not _looks_non_oncology_product(product_name):
                generics = (record.get("openfda") or {}).get("generic_name") or []
                drug_name = next(
                    (name for generic in generics if (name := self.get_nci_name(generic))),
                    None,
                )
            if not drug_name:
                continue

            record_id = self.make_record_id(self.source_id, drug_name, record["event_id"])

            results.append(
                DrugAlert(
                    record_id=record_id,
                    source_id=self.source_id,
                    source_org=self.source_org,
                    source_country=record["country"],
                    source_url=self._official_html_url(record),
                    publish_date=parse_date(record["report_date"]).isoformat().split("T")[0],
                    manufacturer=manufacturer,
                    distributor=distributor,
                    reason=record["reason_for_recall"],
                    more_info=description + " " + record["code_info"],
                    product_name=drug_name,
                    scraped_at=datetime.now(timezone.utc).isoformat(),
                )
            )

        if upload_to_db:
            with sqlite3.connect(self.db_path) as conn:
                upsert_df(conn, results)
        return results
