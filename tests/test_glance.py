"""At-a-glance headlines on public notices, read from saved text only."""

from apps.api.services.glance import glance


def _record(source_id, reason, more_info=""):
    return {"source_id": source_id, "reason": reason, "more_info": more_info}


def test_fda_category_with_detail_gives_problem_and_event():
    found = glance(
        _record(
            "FDA_US",
            "Temperature Abuse: Product was stored incorrectly in a controlled room "
            "temperature environment instead of a refrigerated environment.",
            "Gemcitabine Injection, 1 g/26.3 mL, Lot #: 23D12A, Exp 03/2025",
        )
    )
    assert found["kind"] == "quality_problem"
    assert found["problem"] == "temperature"
    assert found["event"].startswith("Product was stored incorrectly")
    assert found["scope"] == "listed_lots"
    assert found["lots"] == ["23D12A"]


def test_bare_fda_category_leaves_event_to_plain_wording():
    found = glance(_record("FDA_US", "Lack of Assurance of Sterility", "Lot: 45044"))
    assert found["problem"] == "sterility"
    assert found["event"] is None


def test_health_canada_category_takes_event_from_notice_text():
    found = glance(
        _record(
            "HEALTH_CANADA",
            "Product quality",
            "Product quality. Bleomycin for Injection USP: Glass Particulate",
        )
    )
    assert found["kind"] == "quality_problem"
    assert found["problem"] == "particles"
    assert found["event"] == "Bleomycin for Injection USP: Glass Particulate"
    assert found["scope"] == "not_stated"


def test_safety_warning_has_no_lot_scope():
    found = glance(
        _record(
            "HEALTH_CANADA",
            "New safety information - Labelling",
            "New safety information - Labelling. ITOVEBI (inavolisib) and the Risk of "
            "Life-Threatening Ketoacidosis",
        )
    )
    assert found["kind"] == "safety_warning"
    assert found["scope"] == "not_applicable"
    assert found["problem"] is None
    assert found["event"].startswith("ITOVEBI")


def test_shortage_import_is_a_supply_notice_not_a_label_error():
    found = glance(
        _record(
            "HEALTH_CANADA",
            "Product safety - Supply - Labelling",
            "Product safety - Supply - Labelling. Importation of Chinese-Authorized "
            "Ifosfamide for Injection due to the Current Shortage",
        )
    )
    assert found["kind"] == "supply"
    assert found["problem"] is None
    assert found["scope"] == "not_applicable"


def test_counterfeit_headline_keeps_regulator_wording_and_batches():
    found = glance(
        _record(
            "NAFDAC_NG",
            "Alert on Confirmed Counterfeits of Avastin in Nigeria",
            "Batch Number: H0223B08, H4239A70 Expiry Date: 07/ 2026, 10/2026",
        )
    )
    assert found["kind"] == "counterfeit"
    assert found["event"] == "Alert on Confirmed Counterfeits of Avastin in Nigeria"
    assert found["lots"] == ["H0223B08", "H4239A70"]


def test_all_lots_and_unapproved():
    found = glance(
        _record(
            "FDA_US",
            "CGMP Deviations: These products have been found to be misbranded as "
            "unapproved new drugs",
            "All lots within expiry",
        )
    )
    assert found["kind"] == "unauthorised"
    assert found["scope"] == "all_lots"


def test_duration_is_not_a_lot():
    found = glance(
        _record(
            "FDA_US",
            "Failed Dissolution Specifications: lot RZ1598 exceeded the specification "
            "limit at the 14-month timepoint.",
        )
    )
    assert found["lots"] == ["RZ1598"]


def test_empty_record_claims_nothing():
    assert glance({}) == {
        "kind": None,
        "compounded": False,
        "problem": None,
        "event": None,
        "scope": "not_stated",
        "lots": [],
        "lot_count": 0,
    }


def test_public_search_returns_a_glance_for_every_notice(api_client):
    client = api_client
    page = client.get("/api/alerts", params={"page_size": 50}).json()
    assert page["items"]
    assert all("glance" in item for item in page["items"])
    detail = client.get(f"/api/alerts/{page['items'][0]['record_id']}").json()
    assert detail["glance"] == page["items"][0]["glance"]
