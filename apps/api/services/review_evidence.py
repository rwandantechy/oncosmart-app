"""Evidence that reviewers can inspect before publishing a notice."""

from functools import lru_cache
from pathlib import Path

from src.scrapers.oncology import OncologyMedicines

from ..core.settings import drugs_catalog_path
from .source_links import fda_enforcement_record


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
    return {
        **item,
        "catalog_match": match.label if match else None,
        "matched_inns": list(match.ingredients) if match else [],
        "source_recall_number": recall_number,
        "source_fallback_url": fallback_url,
    }
