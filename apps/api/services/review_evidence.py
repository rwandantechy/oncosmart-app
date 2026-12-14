"""Evidence that reviewers can inspect before publishing a notice."""

import re
from functools import lru_cache
from pathlib import Path

from src.scrapers.eligibility import publication_decision
from src.scrapers.oncology import OncologyMedicines

from ..core.settings import drugs_catalog_path
from .source_links import FDA_DRUG_RECALL_PATTERN, fda_enforcement_record, fda_recall_data_url


@lru_cache(maxsize=1)
def _catalog(path: Path, modified_at: int) -> OncologyMedicines:
    return OncologyMedicines.load(path)


def with_review_evidence(item: dict) -> dict:
    match = None
    if item.get("product_name"):
        path = drugs_catalog_path()
        try:
            match = _catalog(path, path.stat().st_mtime_ns).match(item["product_name"])
        except (OSError, ValueError, KeyError, TypeError):
            # The source notice remains available when catalog data is missing.
            pass

    recall_number, fallback_url = fda_enforcement_record(item.get("source_id"), item.get("source_url"))
    key = (item.get("affected_product") or {}).get("source_key")
    if item.get("source_id") == "FDA_US" and key and re.fullmatch(FDA_DRUG_RECALL_PATTERN, key):
        recall_number, fallback_url = key, fda_recall_data_url(key)
    decision = publication_decision(item, drugs_catalog_path())
    errors = [error for error in item.get("validation_errors", []) if not error.startswith("Oncology eligibility ")]
    if decision.status != "eligible":
        errors.append(f"Oncology eligibility {decision.status}: {decision.reason}")
    return {
        **item,
        "catalog_match": match.label if match else None,
        "matched_inns": list(decision.ingredients) if item.get("affected_product") else list(match.ingredients) if match else [],
        "validation_errors": errors,
        "oncology_eligibility": decision.status,
        "scope_unclear": decision.scope_unclear,
        "eligibility_reason": decision.reason,
        "eligibility_evidence": list(decision.evidence),
        "source_recall_number": recall_number,
        "source_fallback_url": fallback_url,
    }
