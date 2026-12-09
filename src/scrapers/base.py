"""Base scraper utilities shared across site-specific scrapers."""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, final

import requests
from bs4 import BeautifulSoup

from src.models import DrugAlert
from src.scrapers.eligibility import AffectedProduct, load_eligibility

from .oncology import OncologyMedicines
from .utils import (
    NON_DRUG_LEADING_TOKENS,
    extract_drug_token,
    match_oncology_token,
    read_json,
)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


class BaseScraper:
    """Base class for site-specific scrapers and catalogue refresh."""

    collect_candidates = False

    def __init__(
        self,
        url: Optional[str] = None,
        *,
        args: Optional[Dict[str, Any]] = None,
        timeout: int = 30,
        start_date: Optional[datetime] = None,
        db_bath: Optional[str] = None,
        oncology_drugs_path: Optional[str] = None,
    ) -> None:
        """Initialize the scraper with a base URL and optional request args."""

        self.url = url
        self.args = args or {}
        self.timeout = timeout
        self.start_date = start_date
        self.search_url = "https://webapis.oncology.gov/drugdictionary/v1/Drugs/search"
        self.nci_url = "https://www.cancer.gov/about-cancer/treatment/drugs/cancer-drugs"

        # Safe default UA
        self.args.setdefault("headers", {})
        self.args["headers"].setdefault(
            "User-Agent",
            "Mozilla/5.0 (compatible; EDM-Dashboard/1.0; +https://everydosematters.org)",
        )
        self.oncology_drugs_path = oncology_drugs_path or str(DATA_DIR / "nci_oncology_drugs.json")
        self.oncology_drugs_catalog_path = str(
            Path(self.oncology_drugs_path).with_name("nci_oncology_drugs_catalog.json")
        )
        catalog_path = Path(self.oncology_drugs_catalog_path)
        self.oncology_drugs = (
            OncologyMedicines.load(catalog_path, include_verified_aliases=False)
            if catalog_path.is_file()
            else read_json(self.oncology_drugs_path)
        )
        self._legacy_tokens = read_json(self.oncology_drugs_path)
        self.db_path = db_bath or str(DATA_DIR / "recalls.db")
        self.nci_origin = "https://www.cancer.gov"

    def scrape(self, url: Optional[str] = None) -> Dict[str, Any]:
        """Fetch a URL and return minimal response metadata plus parsed HTML."""

        target = url or self.url
        resp = requests.get(target, timeout=self.timeout, **self.args)
        resp.raise_for_status()

        html = resp.text
        soup = BeautifulSoup(html, "html.parser")

        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()

        return {
            "final_url": resp.url,
            "status_code": resp.status_code,
            "html": soup,
            "body": resp.content,
        }

    def get_json(self, url: str, params: dict) -> Dict:
        """Fetch a json instead."""

        r = requests.get(url, params=params)
        data = r.json()
        return data

    def standardize(self, upload_to_db: bool = False) -> List[DrugAlert]:
        """Standardize the scraper's data into a list of DrugAlert objects."""

        raise NotImplementedError

    @final
    def make_record_id(self, source_id: str, drug_name: str, record_id: str) -> str:
        """Build a stable record identifier from heterogeneous parts."""

        raw = "||".join([source_id, drug_name, record_id])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @final
    def get_nci_name(self, drug_name: str, approved_drugs: list = None) -> Optional[str]:
        """Look up the NCI dictionary for a product name or phrase."""

        if approved_drugs is None:
            approved_drugs = []
        if not drug_name:
            return None
        if not approved_drugs:
            approved_drugs = self.oncology_drugs
        if not approved_drugs:
            approved_drugs = self.fetch_oncology_drug_names()

        if isinstance(approved_drugs, OncologyMedicines):
            match = approved_drugs.match(drug_name)
            if not match:
                return None
            # Keep established product labels used as part of existing recall IDs.
            legacy = match_oncology_token(drug_name, self._legacy_tokens)
            if legacy and (legacy == match.label.split()[0] or legacy.lower() in match.ingredients):
                return legacy
            return match.label

        return match_oncology_token(drug_name, approved_drugs)

    def _absolute_nci_url(self, href: str) -> str:
        href = (href or "").strip()
        if href.startswith("http://") or href.startswith("https://"):
            return href
        if href.startswith("/"):
            return f"{self.nci_origin}{href}"
        return f"{self.nci_origin}/about-cancer/treatment/drugs/{href}"

    def fetch_oncology_drug_names(self) -> list[str]:
        """Get the approved cancer drugs and their official NCI page links."""

        response = requests.get(self.nci_url, headers=self.args["headers"], timeout=30)
        response.raise_for_status()

        soup = BeautifulSoup(response.text, "html.parser")

        drug_names: list[str] = []
        catalog: list[dict] = []
        seen_tokens: set[str] = set()
        entries_by_page: dict[str, dict] = {}

        # The page lists drugs as links inside the main content area.
        # Keep the real href — brand names often resolve to a different slug.
        div = soup.select("div.usa-prose.usa-prose--ncids-full-html")
        uls = div[0].select("ul.usa-list.usa-list--unstyled")
        for ul in uls:
            for li in ul.select("li"):
                anchor = li.find("a", href=True)
                label = (anchor.get_text(" ", strip=True) if anchor else li.get_text(strip=True))
                token = extract_drug_token(label)
                if token and token not in NON_DRUG_LEADING_TOKENS and token not in seen_tokens:
                    seen_tokens.add(token)
                    drug_names.append(token)

                if not anchor:
                    continue
                info_url = self._absolute_nci_url(anchor["href"])
                page_id = info_url.rstrip("/").rsplit("/", 1)[-1].lower()
                if not page_id:
                    continue
                if page_id in entries_by_page:
                    entries_by_page[page_id].setdefault("aliases", []).append(label)
                    continue
                entry = {
                    "id": page_id,
                    "name": label,
                    "info_url": info_url,
                    "match_token": token or page_id,
                }
                entries_by_page[page_id] = entry
                catalog.append(entry)

        previous = Path(self.oncology_drugs_catalog_path)
        if previous.is_file():
            previous_entries = read_json(str(previous))
            fields = {"oncology_eligibility", "eligibility_ingredients", "verified_aliases"}
            for entry in previous_entries:
                target = entries_by_page.get(entry["id"])
                if target is None:
                    catalog.append(entry)
                else:
                    target.update({key: entry[key] for key in fields if key in entry})
                    aliases = [*target.get("aliases", []), *entry.get("aliases", [])]
                    if entry["name"] != target["name"]:
                        aliases.append(entry["name"])
                    if aliases:
                        target["aliases"] = list(dict.fromkeys(aliases))
        self.oncology_drugs = OncologyMedicines(catalog, include_verified_aliases=False)
        self._legacy_tokens = drug_names
        with open(self.oncology_drugs_path, "w", encoding="utf-8") as handle:
            json.dump(drug_names, handle, indent=2)
        with open(self.oncology_drugs_catalog_path, "w", encoding="utf-8") as handle:
            json.dump(catalog, handle, indent=2)
        return drug_names

    def evidence_alert(self, product: AffectedProduct, **fields):
        from src.pipeline.models import DraftAlert

        classification = load_eligibility(Path(self.oncology_drugs_catalog_path)).classify(product)
        if not self.collect_candidates and classification.status != "eligible":
            return None
        return DraftAlert(**fields, affected_product=product)
