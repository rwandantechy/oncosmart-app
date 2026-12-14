"""Phase 1 cross-market evidence: lot and company reading, quote checks, notice links."""

import sqlite3

import pytest

from src.crossmarket import applicability
from src.crossmarket.companies import companies_from_text, company_key
from src.crossmarket.evidence import NoticeExtraction, verify
from src.crossmarket.linking import facts, links, lot_lookup, market
from src.crossmarket.lots import lots_from_text, normalize_lot
from src.scrapers.eligibility import load_eligibility

# Lot formats copied from published FDA and NAFDAC notices in the snapshot.
LOT_CASES = [
    (
        "Lot, expiry:   RPTH0125A Jan 31, 2028;   RPTH0225A Jan 31, 2028;",
        ["RPTH0125A", "RPTH0225A"],
    ),
    (
        "Lot #: C274-000044756, C274-000044757, Exp 8-30-2025; C274-000044832",
        ["C274000044756", "C274000044757", "C274000044832"],
    ),
    ("Vital Care Compounder Lots: 60618, BUD: 5/6/2023; 66536, BUD: 7/8/2023", ["60618", "66536"]),
    ("Batch Number: H0223B08, H4239A70 Expiry Date: 07/ 2026, 10/2026", ["H0223B08", "H4239A70"]),
    (
        "Lot# ME2713; Exp. 02/2025 Lot # MF8286, ML1860; Exp. 04/2025",
        ["ME2713", "MF8286", "ML1860"],
    ),
    ("Lot: P300197 AUG2025, P400113 MAY26", ["P300197", "P400113"]),
    ("Fluorouracil 4.5% Cream Lot: 45044 Discard by: 8/2/2020", ["45044"]),
    ("Lot: FE22001A, Exp 01/2024 NDC 68001-313-56 Lot 1", ["FE22001A"]),
    ("McKesson is not able to identify the particular lot number received by a consignee", []),
    ("Distributed by: Akorn Operating Company, LLC. ALL NDCs All Lots", []),
]


@pytest.mark.parametrize(("text", "expected"), LOT_CASES)
def test_lot_reader_keeps_codes_and_drops_dates_doses_and_identifiers(text, expected):
    assert lots_from_text(text) == expected


def test_lot_codes_compare_without_labels_or_separators():
    assert (
        normalize_lot("Lot #: C274-000044756") == normalize_lot("c274 000044756") == "C274000044756"
    )
    assert normalize_lot("ABC") is None
    assert normalize_lot("Lot: none") is None


def test_company_reader_keeps_the_role_the_notice_states():
    text = (
        "Cisplatin Injection, Rx Only, Manufactured for: Accord Healthcare Inc., Durham, NC. "
        "Manufactured by: Intas Pharmaceuticals Limited, Ahmedabad, India."
    )
    assert {(company.role, company.key) for company in companies_from_text(text)} == {
        ("manufactured_for", "accord healthcare"),
        ("manufacturer", "intas pharmaceuticals"),
    }
    romania = "Rx Only, Mfd. in Romania By: Sindan Pharma SRL For BluePoint Laboratories, NDC 68001"
    assert {(company.role, company.name) for company in companies_from_text(romania)} == {
        ("manufacturer", "Sindan Pharma SRL"),
        ("manufactured_for", "BluePoint Laboratories"),
    }
    assert companies_from_text("Azacitidine for Injection 100mg/vial") == []
    assert company_key("Teva Pharmaceuticals USA, Inc.") == "teva pharmaceuticals"


def test_notice_hints_and_questions_separate_compounded_and_counterfeit_notices():
    compounded = "MITOMYCIN INJECTION, Vital Care Compounder, Lots: 60618, BUD: 5/6/2023"
    assert [hint.notice_type for hint in applicability.hints(compounded)] == ["compounded"]
    assert (
        applicability.hints("Confirmed counterfeit of Avastin 400mg")[0].notice_type
        == "counterfeit"
    )
    assert applicability.scope_hint("Megestrol, ALL NDCs All Lots") == ("all_lots", "ALL NDCs")

    questions = applicability.questions("compounded")
    assert questions["registered_elsewhere"]["status"] == "not_applicable"
    assert applicability.questions("counterfeit")["lot_elsewhere"]["status"] == "different_meaning"
    assert {item["status"] for item in applicability.questions("unclear").values()} == {
        "needs_review"
    }


SOURCE = (
    "NAFDAC Public Alert. Confirmed counterfeit of Avastin 400mg/16ml in Nigeria. "
    "Product name: Avastin 400mg/16ml Batch Number: H4239A70 Expiry Date: 10/2026. "
    "Marketing Authorisation Holder: Roche."
)


def test_verification_keeps_only_values_grounded_in_the_source():
    proposed = NoticeExtraction.model_validate(
        {
            "notice_type": "counterfeit",
            "notice_type_quote": "Confirmed counterfeit of Avastin",
            "scope": "listed_lots",
            "scope_quote": "Batch Number: H4239A70",
            "products": [
                {
                    "name": {
                        "value": "Avastin 400mg/16ml",
                        "quote": "Product name:  Avastin 400mg/16ml",
                    },
                    "generic_names": [{"value": "bevacizumab", "quote": "Avastin (bevacizumab)"}],
                    "lots": [
                        {
                            "lot": "H4239A70",
                            "expiry": "10/2026",
                            "quote": "Batch Number: H4239A70 Expiry Date: 10/2026",
                        },
                        {"lot": "H9999A99", "expiry": None, "quote": "Batch Number: H9999A99"},
                        {"lot": "H4239A70", "expiry": "12/2027", "quote": "Batch Number: H4239A70"},
                    ],
                    "companies": [
                        {
                            "name": "Roche",
                            "role": "marketing_authorisation_holder",
                            "quote": "Marketing Authorisation Holder: Roche",
                        },
                        {
                            "name": "Genentech",
                            "role": "manufacturer",
                            "quote": "Marketing Authorisation Holder: Roche",
                        },
                    ],
                    "distribution": {"value": "Ghana", "quote": "distributed in Ghana"},
                },
                {"name": {"value": "Tecentriq", "quote": "Tecentriq 1200mg"}},
            ],
        }
    )
    checked = verify(proposed, SOURCE)
    (product,) = checked.extraction.products
    assert checked.extraction.notice_type == "counterfeit"
    assert [(lot.lot, lot.expiry) for lot in product.lots] == [
        ("H4239A70", "10/2026"),
        ("H4239A70", None),
    ]
    assert [company.name for company in product.companies] == ["Roche"]
    assert product.generic_names == [] and product.distribution is None
    assert {item.claimed for item in checked.rejected} == {
        "bevacizumab",
        "H9999A99",
        "Genentech",
        "Ghana",
        "Tecentriq",
    }


def test_a_classification_without_a_grounded_quote_becomes_unclear():
    proposed = NoticeExtraction(
        notice_type="compounded", notice_type_quote="Compounded by Example", scope="all_lots"
    )
    checked = verify(proposed, SOURCE)
    assert (checked.extraction.notice_type, checked.extraction.scope) == ("unclear", "unclear")
    assert {item.path for item in checked.rejected} == {"notice_type", "scope"}


def notice(record_id, source_id, product_name, more_info, source_country=None):
    return {
        "record_id": record_id,
        "source_id": source_id,
        "source_org": source_id,
        "source_country": source_country,
        "product_name": product_name,
        "more_info": more_info,
        "reason": "",
        "publish_date": "2026-11-01",
        "manufacturer": None,
    }


RECORDS = [
    notice(
        "fda-1",
        "FDA_US",
        "Bevacizumab",
        "Avastin (bevacizumab) 400 mg/16 mL vial, Manufactured by: Genentech, Inc., "
        "South San Francisco. Lot #: H4239A70, Exp 10/2026",
    ),
    notice("ng-1", "NAFDAC_NG", "Avastin", "Batch Number: H4239A70 Expiry Date: 10/2026"),
    notice(
        "uk-1",
        "MHRA_UK",
        "Avastin",
        "Avastin 400 mg, Manufactured by: Genentech Inc South San Francisco, Batch: Z1234567",
    ),
    notice("ng-2", "NAFDAC_NG", "Herceptin", "Batch Number: H4239A70 Expiry Date: 10/2026"),
    notice(
        "fda-2",
        "FDA_US",
        "Avastin",
        "Avastin (bevacizumab) 100 mg/4 mL, Lot #: H4239A70",
        source_country="India",
    ),
    notice("fda-4", "FDA_US", "Bevacizumab", "Bevacizumab compounded syringe, Lot: 68622"),
    notice("fda-3", "FDA_US", "Mystery product", "Lot #: H4239A70"),
]


@pytest.fixture(scope="module")
def matcher():
    return load_eligibility()


def test_links_need_a_shared_ingredient_and_rank_lots_before_firms(matcher):
    notices = [facts(record, matcher) for record in RECORDS]
    found = {link.record_id: link for link in links(notices[0], notices)}
    assert list(found) == ["ng-1", "uk-1", "fda-2"]
    assert found["ng-1"].basis == ("lot",) and found["ng-1"].shared_lots == ("H4239A70",)
    assert found["uk-1"].basis == ("company",) and found["uk-1"].shared_companies == ("genentech",)
    # Same lot code on a different medicine or an unidentified product, or the
    # same ingredient alone, is not a link.
    assert {"ng-2", "fda-3", "fda-4"}.isdisjoint(found)
    # The FDA row stored with India as its country is still a U.S. notice.
    assert market(RECORDS[4]) == "united states" and found["fda-2"].same_market


def test_structured_batches_are_preferred_and_labelled(matcher):
    record = notice("ng-3", "NAFDAC_NG", "Avastin", "Batch Number: H4239A70")
    found = facts(record, matcher, {"name": "Avastin 400mg", "batches": ["h4239-a70", "B3071A12"]})
    assert dict(found.lots) == {"H4239A70": "structured", "B3071A12": "structured"}
    assert [item.record_id for item in lot_lookup("lot h4239a70", [found])] == ["ng-3"]


@pytest.fixture
def snapshot_db(tmp_path, monkeypatch):
    path = tmp_path / "v2.db"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE alerts (record_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, "
        "source_org TEXT NOT NULL, source_url TEXT NOT NULL, product_name TEXT, "
        "source_country TEXT, manufacturer TEXT, distributor TEXT, publish_date TEXT, "
        "scraped_at TEXT NOT NULL, reason TEXT, more_info TEXT, snapshot_id TEXT NOT NULL)"
    )
    for record in RECORDS:
        db.execute(
            "INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                record["record_id"],
                record["source_id"],
                record["source_org"],
                "https://example.org/notice",
                record["product_name"],
                record["source_country"],
                None,
                None,
                record["publish_date"],
                "2026-11-02",
                "",
                record["more_info"],
                "test",
            ),
        )
    db.commit()
    db.close()
    monkeypatch.setenv("V2_DATABASE", str(path))
    monkeypatch.delenv("V2_LIVE_PUBLICATION", raising=False)
    return path


def test_crossmarket_routes_are_for_administrators_only(api_client, access_token, snapshot_db):
    from apps.api.core import settings

    path = "/api/admin/crossmarket/alerts/fda-1/candidates"
    assert api_client.get(path).status_code == 401
    researcher = {"Authorization": f"{settings.AUTH_SCHEME} {access_token()}"}
    assert api_client.get(path, headers=researcher).status_code == 403


@pytest.fixture
def admin_headers(access_token):
    from apps.api.core import settings

    return {"Authorization": f"{settings.AUTH_SCHEME} {access_token(role=settings.ADMIN_ROLE)}"}


def test_candidates_route_lists_other_markets_by_default(api_client, admin_headers, snapshot_db):
    response = api_client.get(
        "/api/admin/crossmarket/alerts/fda-1/candidates", headers=admin_headers
    )
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    body = response.json()
    assert [item["record_id"] for item in body["candidates"]] == ["ng-1", "uk-1"]
    assert body["candidates"][0]["shared_lots"] == [
        {"lot": "H4239A70", "sources": ["notice_text", "notice_text"]}
    ]
    every = api_client.get(
        "/api/admin/crossmarket/alerts/fda-1/candidates",
        params={"include_same_market": True},
        headers=admin_headers,
    ).json()
    assert [item["record_id"] for item in every["candidates"]][-1] == "fda-2"
    missing = api_client.get(
        "/api/admin/crossmarket/alerts/unknown/candidates", headers=admin_headers
    )
    assert missing.status_code == 404


def test_lot_route_finds_every_notice_naming_a_code(api_client, admin_headers, snapshot_db):
    body = api_client.get(
        "/api/admin/crossmarket/lots", params={"lot": "h4239-a70"}, headers=admin_headers
    ).json()
    assert body["lot"] == "H4239A70"
    assert {item["record_id"] for item in body["notices"]} == {
        "fda-1",
        "ng-1",
        "ng-2",
        "fda-2",
        "fda-3",
    }


def test_extraction_without_ai_returns_the_rule_based_reading(
    api_client, admin_headers, snapshot_db, monkeypatch
):
    monkeypatch.setenv("V2_AI_ENABLED", "false")
    from apps.api.services import crossmarket

    monkeypatch.setattr(crossmarket, "_official_evidence", lambda record: ("", ""))
    response = api_client.post(
        "/api/admin/crossmarket/alerts/fda-4/extraction", headers=admin_headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["generated"] is False and body["source_scope"] == "saved_record"
    assert body["baseline"]["lots"] == ["68622"]
    assert body["baseline"]["notice_type_hints"] == [
        {"notice_type": "compounded", "phrase": "compounded"}
    ]
    assert {item["status"] for item in body["questions"].values()} == {"needs_review"}


def test_extraction_discards_model_claims_missing_from_the_source(
    api_client, admin_headers, snapshot_db, monkeypatch
):
    monkeypatch.setenv("V2_AI_ENABLED", "true")
    from apps.api.services import crossmarket

    monkeypatch.setattr(
        crossmarket, "_official_evidence", lambda record: ("https://www.nafdac.gov.ng/x", SOURCE)
    )
    monkeypatch.setattr(
        crossmarket, "active_provider", lambda: type("P", (), {"explain_timeout": 1})()
    )
    claimed = {
        "notice_type": "counterfeit",
        "notice_type_quote": "Confirmed counterfeit of Avastin",
        "scope": "listed_lots",
        "scope_quote": "Batch Number: H4239A70",
        "products": [
            {
                "name": {
                    "value": "Avastin 400mg/16ml",
                    "quote": "Product name: Avastin 400mg/16ml",
                },
                "lots": [
                    {
                        "lot": "H4239A70",
                        "expiry": "10/2026",
                        "quote": "Batch Number: H4239A70 Expiry Date: 10/2026",
                    },
                    {"lot": "Q0000Z00", "expiry": None, "quote": "Batch Number: Q0000Z00"},
                ],
            }
        ],
    }
    monkeypatch.setattr(crossmarket, "generate_json_with_failover", lambda *a, **k: (None, claimed))
    body = api_client.post(
        "/api/admin/crossmarket/alerts/ng-1/extraction", headers=admin_headers
    ).json()
    assert body["generated"] is True and body["source_scope"] == "official_source"
    assert [lot["lot"] for lot in body["extraction"]["products"][0]["lots"]] == ["H4239A70"]
    assert [item["claimed"] for item in body["rejected"]] == ["Q0000Z00"]
    assert body["questions"]["registered_elsewhere"]["status"] == "different_meaning"


@pytest.fixture
def review_store(snapshot_db, monkeypatch):
    import os
    from urllib.parse import urlsplit
    from uuid import uuid4

    uri = os.environ.get("EDM_TEST_MONGO_URI")
    if not uri:
        pytest.skip("Set EDM_TEST_MONGO_URI to a disposable localhost Mongo server.")
    if urlsplit(uri).hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("The cross-market review tests require a localhost Mongo server.")
    from apps.api.db import mongo

    name = "edm_crossmarket_test_" + uuid4().hex
    monkeypatch.setenv("MONGODB_URI", uri)
    monkeypatch.setenv("MONGODB_DATABASE", name)
    yield
    mongo.client().drop_database(name)


def test_saving_reviews_needs_the_store(snapshot_db, monkeypatch):
    from apps.api.schemas.crossmarket import Assessment
    from apps.api.services import crossmarket

    # Sign-in already needs Atlas, so this guards direct service use.
    monkeypatch.delenv("MONGODB_URI", raising=False)
    with pytest.raises(crossmarket.ReviewsUnavailable):
        crossmarket.save_assessment(
            "ng-1", Assessment(notice_type="counterfeit", scope="listed_lots"), "admin"
        )


def test_an_unreachable_store_still_shows_candidates(
    api_client, admin_headers, snapshot_db, monkeypatch
):
    monkeypatch.setenv("MONGODB_URI", "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=200")
    view = api_client.get("/api/admin/crossmarket/alerts/fda-1/candidates", headers=admin_headers)
    assert view.status_code == 200, view.text
    body = view.json()
    assert body["reviews_available"] is False
    assert [item["review"] for item in body["candidates"]] == [None, None]


def test_assessment_sets_the_questions_and_flags_a_changed_notice(
    api_client, admin_headers, review_store, snapshot_db
):
    base = "/api/admin/crossmarket/alerts/ng-1"
    body = {"notice_type": "counterfeit", "scope": "listed_lots", "note": "NAFDAC confirmed fakes"}
    saved = api_client.put(f"{base}/assessment", json=body, headers=admin_headers)
    assert saved.status_code == 200, saved.text
    assert saved.json()["questions"]["same_presentation"]["status"] == "not_applicable"

    view = api_client.get(f"{base}/candidates", headers=admin_headers).json()
    assert view["reviews_available"] is True
    assert view["assessment"]["notice_type"] == "counterfeit"
    assert view["assessment"]["outdated"] is False
    assert view["questions"]["registered_elsewhere"]["status"] == "different_meaning"

    db = sqlite3.connect(snapshot_db)
    db.execute(
        "UPDATE alerts SET more_info = 'Batch Number: H4239A70, B3071A12' WHERE record_id='ng-1'"
    )
    db.commit()
    db.close()
    view = api_client.get(f"{base}/candidates", headers=admin_headers).json()
    assert view["assessment"]["outdated"] is True

    bad = api_client.put(
        f"{base}/assessment", json={**body, "notice_type": "rumour"}, headers=admin_headers
    )
    assert bad.status_code == 422


def test_link_decisions_hold_from_both_sides_and_go_stale_with_new_evidence(
    api_client, admin_headers, review_store, snapshot_db
):
    path = "/api/admin/crossmarket/alerts/fda-1/links/ng-1"
    saved = api_client.put(
        path, json={"decision": "same_lot", "note": "Same lot"}, headers=admin_headers
    )
    assert saved.status_code == 200, saved.text

    reverse = api_client.get(
        "/api/admin/crossmarket/alerts/ng-1/candidates", headers=admin_headers
    ).json()
    review = next(item for item in reverse["candidates"] if item["record_id"] == "fda-1")["review"]
    assert review["decision"] == "same_lot" and review["outdated"] is False

    firm_only = "/api/admin/crossmarket/alerts/fda-1/links/uk-1"
    refused = api_client.put(firm_only, json={"decision": "same_lot"}, headers=admin_headers)
    assert refused.status_code == 422
    assert (
        api_client.put(firm_only, json={"decision": "unsure"}, headers=admin_headers).status_code
        == 200
    )

    unlinked = "/api/admin/crossmarket/alerts/fda-1/links/ng-2"
    assert (
        api_client.put(unlinked, json={"decision": "not_same"}, headers=admin_headers).status_code
        == 409
    )

    db = sqlite3.connect(snapshot_db)
    db.execute(
        "UPDATE alerts SET more_info = 'Batch Number: H4239A70, Z1234567' WHERE record_id='ng-1'"
    )
    db.commit()
    db.close()
    view = api_client.get(
        "/api/admin/crossmarket/alerts/fda-1/candidates", headers=admin_headers
    ).json()
    review = next(item for item in view["candidates"] if item["record_id"] == "ng-1")["review"]
    assert review["outdated"] is False
    db = sqlite3.connect(snapshot_db)
    db.execute(
        "UPDATE alerts SET more_info = 'Manufactured by: Genentech, Inc., USA. "
        "Batch Number: H4239A70' WHERE record_id='ng-1'"
    )
    db.commit()
    db.close()
    view = api_client.get(
        "/api/admin/crossmarket/alerts/fda-1/candidates", headers=admin_headers
    ).json()
    review = next(item for item in view["candidates"] if item["record_id"] == "ng-1")["review"]
    assert review["outdated"] is True
