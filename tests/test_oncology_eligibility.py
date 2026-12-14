import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup

from src.pipeline.models import DraftAlert
from src.pipeline.review import service as queue
from src.pipeline.storage import db
from src.scrapers.eligibility import AffectedProduct, load_eligibility, publication_decision
from src.scrapers.fdausa import FDAUSAScraper
from src.scrapers.nafdac import NafDacScraper

FDA_CASES = json.loads((Path(__file__).parent / "test_files/oncology_fda_cases.json").read_text())


@pytest.mark.parametrize("case", FDA_CASES, ids=lambda case: case["record"]["recall_number"])
def test_fda_end_to_end_eligibility(case, tmp_path, monkeypatch):
    monkeypatch.setenv("PIPELINE_RAW_DIR", str(tmp_path))
    scraper = FDAUSAScraper(datetime(2020, 1, 1))
    scraper.collect_candidates = True
    with patch.object(scraper, "_fetch_all_openfda", return_value=[case["record"]]):
        (draft,) = scraper.standardize()
    assert Path(draft.raw_path).is_file()
    assert draft.affected_product.source_key == case["record"]["recall_number"]
    assert publication_decision(draft.model_dump()).status == case["expected"]


@pytest.mark.parametrize(
    ("name", "status", "ingredients"),
    [
        ("MabThera 500mg/50ml", "eligible", ("rituximab",)),
        ("Jakavi tablets", "eligible", ("ruxolitinib",)),
        ("Teysuno", "eligible", ("gimeracil", "oteracil", "tegafur")),
        ("Pertuzumab and Trastuzumab", "eligible", ("hyaluronidase", "pertuzumab", "trastuzumab")),
        ("Avastin intravitreal injection", "excluded", ("bevacizumab",)),
        ("Opzelura cream", "excluded", ("ruxolitinib",)),
        ("Unnamed pack with Keytruda in rationale", "conditional", ()),
        ("5-FU", "conditional", ("fluorouracil",)),
        ("5-fluorouracil (intravenous)", "eligible", ("fluorouracil",)),
        ("ICE", "conditional", ()),
    ],
)
def test_exact_and_formulation_rules(name, status, ingredients):
    affected = AffectedProduct(name=name, source_url="https://www.ema.europa.eu/example")
    result = load_eligibility().classify(affected)
    assert result.status == status
    assert result.ingredients == ingredients
    if status == "eligible":
        assert result.evidence


def test_nafdac_affected_rows_keep_lots_with_their_products():
    detail = BeautifulSoup(
        """<table><tr><th>Product Name</th><th>Stated Place of Production</th><th>Batch Number</th></tr>
        <tr><td>Avastin 400 mg</td><td>Germany</td><td>H4239A70</td></tr>
        <tr><td>Avastin 400 mg</td><td>Germany</td><td>H2290A34</td></tr>
        <tr><td>Tecentriq 1200 mg</td><td>Germany</td><td>B3071A12</td></tr></table>""",
        "html.parser",
    )
    scraper = NafDacScraper()
    assert scraper._affected_rows(detail) == [
        ("Avastin 400 mg", ["H4239A70", "H2290A34"]),
        ("Tecentriq 1200 mg", ["B3071A12"]),
    ]


def test_fda_repeat_event_keeps_distinct_product_records():
    base = next(
        case["record"] for case in FDA_CASES if case["record"]["recall_number"] == "D-0074-2027"
    )
    second = {**base, "recall_number": "D-0900-2027", "code_info": "TEST-OTHER-LOT"}
    scraper = FDAUSAScraper(datetime(2020, 1, 1))
    with patch.object(scraper, "_fetch_all_openfda", return_value=[second, base]):
        first, other = scraper.standardize()
    assert first.record_id != other.record_id
    assert first.record_id == scraper.make_record_id("FDA_US", "Abiraterone", base["event_id"])
    assert other.affected_product.batches == ["TEST-OTHER-LOT"]


def test_sqlite_unresolved_excluded_and_conflicting_display_cannot_be_approved(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("PIPELINE_DB", str(tmp_path / "recalls.db"))
    url = "https://www.fda.gov/example"
    base = dict(
        source_id="FDA_US",
        source_org="FDA",
        source_url=url,
        publish_date="2026-11-01",
        scraped_at="2026-11-02",
        reason="Recall.",
    )
    for id, label, definition in [
        ("unknown", "Trastuzumab", None),
        ("excluded", "Propranolol", AffectedProduct(name="Propranolol tablets", source_url=url)),
        ("conflict", "Ondansetron", AffectedProduct(name="Trastuzumab injection", source_url=url)),
        (
            "good",
            "Trastuzumab",
            AffectedProduct(name="Trastuzumab injection", source_url=url, batches=["BATCH-A"]),
        ),
    ]:
        draft = DraftAlert(**base, record_id=id, product_name=label, affected_product=definition)
        assert queue.route_alert(draft) == "review"
        if id == "good":
            assert queue.approve(id)
        else:
            with pytest.raises(ValueError, match="Oncology eligibility"):
                queue.approve(id)
    with db.connect() as connection:
        assert db.get_review(connection, "good").affected_product.batches == ["BATCH-A"]
        assert [row[0] for row in connection.execute("SELECT record_id FROM recalls")] == ["good"]


def test_collection_screen_keeps_unresolved_and_excluded_notices_searchable(tmp_path, monkeypatch):
    from apps.api.services import review

    monkeypatch.setenv("PIPELINE_DB", str(tmp_path / "recalls.db"))
    monkeypatch.setattr(review, "_use_mongo", lambda: False)
    official_url = "https://www.aemps.gob.es/example"

    def draft(product_name, record_id, ingredients=()):
        return DraftAlert(
            record_id=record_id, source_id="AEMPS_ES", source_org="AEMPS",
            publish_date="2026-11-25", scraped_at="2026-12-13T00:00:00Z",
            product_name=product_name, reason="Quality defect", source_url=official_url,
            affected_product=AffectedProduct(
                name=product_name, source_url=official_url, generic_names=list(ingredients),
            ),
        )

    excluded = draft("Vacunas individualizadas de alergia", "allergy")
    unclear = draft("Fórmulas magistrales estériles", "compounded")
    plausible = draft("Brand repair required", "plausible", ["lapatinib"])
    assert publication_decision(excluded.model_dump()).status == "excluded"
    assert publication_decision(unclear.model_dump()).scope_unclear
    assert not publication_decision(plausible.model_dump()).scope_unclear

    queue.retain_screened(excluded)
    queue.route_alert(unclear)
    queue.route_alert(plausible)
    assert [record["record_id"] for record in review.pending()["items"]] == ["plausible"]
    assert {record["record_id"] for record in review.pending(include_screened=True)["items"]} == {
        "allergy", "compounded", "plausible",
    }
    assert review.pending_item("allergy")["status"] == "screened"
    assert not queue.approve("allergy")
    assert not queue.reject("allergy")

    previous = draft("Unknown", "already-rejected")
    queue.route_alert(previous)
    assert queue.reject(previous.record_id)
    queue.retain_screened(previous)
    with db.connect() as connection:
        assert db.get_review(connection, previous.record_id).status.value == "rejected"
