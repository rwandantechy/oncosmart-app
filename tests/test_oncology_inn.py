"""Regressions for ingredient-based intake and public alert search."""

from datetime import datetime

import pytest

from apps.api.schemas.alerts import AlertFilters
from apps.api.services import alerts
from src.scrapers.fdausa import FDAUSAScraper
from src.scrapers.oncology import OncologyMedicines


@pytest.fixture(scope="module")
def medicines():
    return OncologyMedicines.load()


@pytest.mark.parametrize(
    ("notice", "ingredients"),
    [
        ("Falsified DARZALEX", ("daratumumab",)),
        ("Product recall: PHESGO", ("pertuzumab", "trastuzumab")),
        ("Azacitidine injection", ("azacitidine",)),
        ("Glivec 400 mg", ("imatinib",)),
        ("Pembrolizumab", ("pembrolizumab",)),
        ("Amivantamab-vmjw injection", ("amivantamab",)),
        ("Hydroxycarbamide 500 mg", ("hydroxycarbamide",)),
        ("Trastuzumab emtansine", ("trastuzumab emtansine",)),
        ("Arsenic trioxide", ("arsenic trioxide",)),
    ],
)
def test_resolves_active_ingredients(medicines, notice, ingredients):
    assert medicines.match(notice).ingredients == ingredients


@pytest.mark.parametrize(
    "notice",
    [
        "ICE pack recall",
        "CAPOX regimen",
        "AC",
        "Pepcid AC Maximum Strength",
        "Cosmetic talc powder",
        "Arsenic contamination in drinking water",
        "Cisplatinum",
        "Sterile eye drops",
    ],
)
def test_rejects_non_medicine_names(medicines, notice):
    assert medicines.match(notice) is None


def test_fda_accepts_structured_generic_name(monkeypatch):
    scraper = FDAUSAScraper(datetime(2025, 1, 1))
    recall = {
        "event_id": "1234",
        "country": "United States",
        "product_description": "Uncatalogued label 20 mg",
        "reason_for_recall": "Packaging",
        "report_date": "2025-11-05",
        "code_info": "Lot AB12",
        "openfda": {"generic_name": ["ABIRATERONE ACETATE"]},
    }
    monkeypatch.setattr(scraper, "_fetch_all_openfda", lambda *args: [recall])
    [result] = scraper.standardize()
    assert result.product_name == "Abiraterone"


def test_an_inn_search_includes_brand_labels_and_applies_other_filters(mongo_db):
    from apps.api.core import settings

    mongo_db[settings.ALERTS_COLLECTION].insert_many([
        {"_id": "a", "product_name": "Herceptin 600 mg", "reason": "Packaging",
         "source_country": "Nigeria", "publish_date": "2025-01-01"},
        {"_id": "b", "product_name": "Phesgo", "reason": "Falsified",
         "source_country": "Ghana", "publish_date": "2026-01-01"},
        {"_id": "c", "product_name": "Enhertu", "reason": "Packaging",
         "source_country": "Ghana", "publish_date": "2026-01-02"},
    ])
    result = alerts.search(AlertFilters(q="Trastuzumab", country="Ghana", page_size=1))
    assert result["total"] == 1
    assert result["items"][0]["record_id"] == "b"
    result = alerts.search(AlertFilters(q="Packaging"))
    assert result["total"] == 2
