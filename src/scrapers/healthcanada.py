"""Scraper for Health Canada recalls and safety alerts."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import List, Optional
from urllib.parse import urlsplit

import requests

from scrapers.config import HEALTH_CANADA
from src.database import upsert_df
from src.models import DrugAlert
from src.pipeline.storage.raw import save_original
from src.scrapers.eligibility import AffectedProduct

from .base import BaseScraper
from .utils import absolutize, normalize_source_url, parse_date


class HealthCanadaScraper(BaseScraper):
    """Scraper for Health Canada recalls/safety alerts open data JSON feed."""

    def __init__(self, start_date: datetime = None) -> None:
        if start_date is not None and start_date.tzinfo is None:
            start_date = start_date.replace(tzinfo=timezone.utc)

        super().__init__(start_date=start_date)
        self.cfg = HEALTH_CANADA
        self.source_id = self.cfg["source_id"]
        self.source_org = self.cfg["source_org"]

    def _fetch_feed(self) -> list[dict]:
        """Fetch the full JSON feed."""

        resp = requests.get(self.cfg["api_endpoint"], timeout=60)
        resp.raise_for_status()
        data = resp.json()

        if isinstance(data, list):
            return data

        raise ValueError("Unexpected Health Canada feed JSON structure.")

    @staticmethod
    def _norm(s: Optional[str]) -> str:
        return (s or "").strip().lower()

    def _is_health_product_recall(self, rec: dict) -> bool:
        """Check if category is for drugs."""

        category = self._norm(rec.get("Category") or rec.get("category"))

        healthish = (
            "health" in category
            or "drug" in category
            or "biologic" in category
            or "pharamaceutical" in category
            or "vaccine" in category
        )

        return healthish

    def _extract_dates(self, rec: dict) -> tuple[Optional[str], Optional[datetime]]:
        """Extract dates.  - publish_dt (datetime|None) for filtering"""

        # Try likely keys from the feed
        date_str = rec.get("Last updated")

        if not date_str:
            return None, None

        dt = parse_date(date_str)
        # Ensure tz-aware for comparisons
        if dt is not None and dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt.isoformat() if dt else None), dt

    def _affected_table(self, url: str) -> list[tuple[str, list[str]]]:
        origin = urlsplit(url)
        if origin.scheme != "https" or origin.hostname != "recalls-rappels.canada.ca":
            return []
        try:
            response = self.scrape(url)
        except requests.RequestException:
            return []
        page = response["html"]
        products: dict[str, list[str]] = {}
        for table in page.select("main table"):
            headers = [cell.get_text(" ", strip=True).casefold() for cell in table.select("thead th")]
            product = next((i for i, text in enumerate(headers) if text == "product name"), None)
            lot = next((i for i, text in enumerate(headers) if "lot" in text or "batch" in text), None)
            strength = next((i for i, text in enumerate(headers) if text == "strength"), None)
            if product is None:
                continue
            for row in table.select("tbody tr"):
                cells = [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"], recursive=False)]
                if product >= len(cells) or not cells[product]:
                    continue
                name = cells[product]
                if strength is not None and strength < len(cells) and cells[strength] not in name:
                    name = f"{name} {cells[strength]}".strip()
                batches = products.setdefault(name, [])
                if lot is not None and lot < len(cells) and cells[lot] and cells[lot] not in batches:
                    batches.append(cells[lot])
        if products:
            save_original(source_id=self.source_id, source_org=self.source_org, source_url=url,
                          body=response.get("body") or str(page), content_type="text/html")
        return list(products.items())

    def standardize(self, upload_to_db: bool = False) -> List[DrugAlert]:
        """Fetch feed, filter, map to DrugAlert list."""

        results: list[DrugAlert] = []
        data = self._fetch_feed()

        for rec in data:
            if not self._is_health_product_recall(rec):
                continue

            publish_date_iso, publish_dt = self._extract_dates(rec)
            if self.start_date and publish_dt and publish_dt < self.start_date:
                continue

            title = (rec.get("Title") or "").strip()
            product = (rec.get("Product") or "").strip()
            raw_url = (rec.get("URL") or "").strip()
            source_url = normalize_source_url(
                self.source_id, absolutize(self.cfg["base_url"], raw_url)
            ) if raw_url else None
            if not source_url:
                continue
            capture = save_original(
                source_id=self.source_id, source_org=self.source_org, source_url=source_url,
                body=json.dumps(rec), content_type="application/json",
            ) if self.collect_candidates else None
            # A semicolon-delimited product field can identify several products.
            # Preserve the whole original row; never infer a shared lot from the title.
            names = [name.strip() for name in re.split(r";|\n", product) if name.strip()]
            affected_rows = (self._affected_table(source_url) if self.collect_candidates and
                             (self.get_nci_name(product or title) or len(names) > 1) else [])
            affected_rows = affected_rows or [(name, []) for name in names]
            legacy = self.get_nci_name(product or title)
            notice_key = str(rec.get("NID") or source_url)
            for index, (name, batches) in enumerate(affected_rows or ([(title, [])] if title else [])):
                old_label = self.get_nci_name(name)
                label = old_label or name
                record_key = notice_key if (not index or (legacy and old_label == legacy)) else f"{notice_key}:{index}"
                affected = AffectedProduct(
                    name=name, source_url=source_url, source_key=notice_key, batches=batches
                ) if affected_rows else None
                fields = dict(
                    record_id=self.make_record_id(self.source_id, label, record_key),
                    source_id=self.source_id, source_org=self.source_org,
                    source_country=self.cfg.get("source_country", "Canada"), source_url=source_url,
                    publish_date=publish_date_iso.split("T")[0] if publish_date_iso else None,
                    reason=rec.get("Issue"), more_info="Lot(s): " + ", ".join(batches) if batches else title or None,
                    product_name=label,
                    scraped_at=datetime.now(timezone.utc).isoformat(),
                    raw_path=capture.body_path if capture else None,
                )
                if affected:
                    alert = self.evidence_alert(affected, **fields)
                    if alert:
                        results.append(alert)
                elif self.collect_candidates:
                    from src.pipeline.models import DraftAlert
                    results.append(DraftAlert(**fields))

        if upload_to_db:
            with sqlite3.connect(self.db_path) as conn:
                upsert_df(conn, results)

        return results
