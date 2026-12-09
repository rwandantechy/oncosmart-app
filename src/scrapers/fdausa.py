"""Scraper for US FDA recalls and safety alerts."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime, timezone
from typing import List

import requests

from scrapers.config import FDA_US
from src.database import upsert_df
from src.models import DrugAlert
from src.pipeline.storage.raw import save_original
from src.scrapers.eligibility import AffectedProduct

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
            if resp.status_code == 404 and data.get("error", {}).get("code") == "NOT_FOUND" and not skip:
                break
            resp.raise_for_status()
            if not isinstance(data.get("results"), list):
                raise ValueError("FDA enforcement response is missing its results list.")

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

        # Stable ordering ensures rows from one FDA event do not overwrite each other.
        seen = Counter()
        for record in sorted(data, key=lambda item: (str(item.get("event_id") or ""), item.get("recall_number") or "")):
            description = record["product_description"]
            product_name = description.split(",")[0]
            generics = (record.get("openfda") or {}).get("generic_name") or []
            drug_name = self.get_nci_name(product_name)
            if not drug_name and not _looks_non_oncology_product(product_name):
                drug_name = next(
                    (name for generic in generics if (name := self.get_nci_name(generic))), None
                )
            url = self._official_html_url(record)
            number = record.get("recall_number")
            # Keep the established ID for the first matching product. Preserve
            # other FDA recall numbers from the same event as separate rows.
            seed = str(record.get("event_id") or number or description)
            identity = drug_name or product_name
            seen[(seed, identity)] += 1
            if seen[(seed, identity)] > 1:
                seed = number or description
            capture = save_original(
                source_id=self.source_id, source_org=self.source_org, source_url=url,
                body=json.dumps(record), content_type="application/json",
            ) if self.collect_candidates else None
            product = AffectedProduct(
                name=description[:6000], source_url=url, generic_names=generics,
                batches=[record["code_info"]] if record.get("code_info") else [],
                source_key=number or (str(record["event_id"]) if record.get("event_id") else None),
            )
            alert = self.evidence_alert(
                product, record_id=self.make_record_id(self.source_id, identity, seed),
                source_id=self.source_id, source_org=self.source_org,
                source_country=record["country"], source_url=url,
                publish_date=parse_date(record["report_date"]).date().isoformat(),
                manufacturer=self._get_manufacturer(description),
                distributor=self._get_distributor(description),
                reason=record.get("reason_for_recall"), more_info=description + " " + (record.get("code_info") or ""),
                product_name=(drug_name or product_name), scraped_at=datetime.now(timezone.utc).isoformat(),
                raw_path=capture.body_path if capture else None,
            )
            if alert:
                results.append(alert)

        if upload_to_db:
            with sqlite3.connect(self.db_path) as conn:
                upsert_df(conn, results)
        return results
