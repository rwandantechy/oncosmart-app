"""End-to-end product workflows using a disposable local Mongo database."""

import base64
import os
from datetime import date
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from apps.api.app import app
from apps.api.core import security
from apps.api.db import mongo
from apps.api.schemas.auth import SessionUser
from apps.api.schemas.product import Concern, MatchConfirmation
from apps.api.services import product, publication
from src.pipeline.models import DraftAlert
from src.scrapers.eligibility import AffectedProduct


def test_rwanda_handoff_opens_official_poor_quality_reporting_form():
    data = Concern.model_construct(
        product_name="Fictional Medicine X", country=" Rwanda ", batch="FIXTURE-01",
        expiry="", source="", observation="Damaged packaging",
    )
    result = product.handoff(data)
    assert result["label"] == "Rwanda FDA poor-quality product report"
    assert result["url"] == "https://monitoring.rwandafda.gov.rw/poor-quality-monitoring/form/"
    assert "Batch: FIXTURE-01" in result["summary"]
    assert product.handoff(data.model_copy(update={"country": "Other market"}))["url"] is None


def test_market_resources_reuse_reporting_destinations_and_offer_a_directory():
    result = product.market_resources()
    markets = {entry["name"]: entry["links"] for entry in result["markets"]}
    assert set(markets) == set(product.MARKET_NAMES.values())
    for key, name in product.MARKET_NAMES.items():
        label, url = product.HANDOFFS[key]
        assert {"label": label, "url": url} in markets[name]
    assert urlsplit(result["directory_url"]).hostname == "www.who.int"


@pytest.fixture
def product_client(monkeypatch, tmp_path):
    uri = os.environ.get("EDM_TEST_MONGO_URI")
    if not uri:
        pytest.skip("Set EDM_TEST_MONGO_URI to a disposable localhost Mongo server.")
    if urlsplit(uri).hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail("The product integration tests require a localhost Mongo server.")
    name = "edm_product_test_" + uuid4().hex
    monkeypatch.setenv("MONGODB_URI", uri)
    monkeypatch.setenv("MONGODB_DATABASE", name)
    monkeypatch.setenv("V2_LIVE_PUBLICATION", "true")
    # Approval writes through the pipeline store: keep the tracked recalls.db untouched.
    monkeypatch.setenv("PIPELINE_DB", str(tmp_path / "recalls.db"))
    monkeypatch.setenv("V2_AUTH_SECRET", "test-signing-key-with-sufficient-entropy")
    monkeypatch.delenv("V2_ADMIN_EMAILS", raising=False)
    headers = {}
    for role in ("admin", "researcher"):
        identity = SessionUser(id=role, name=role, email=f"{role}@example.com", role=role)
        headers[role] = {"Authorization": f"Bearer {security.issue(identity).access_token}"}
    with TestClient(app) as client:
        try:
            yield client, headers["admin"], headers["researcher"]
        finally:
            mongo.client().drop_database(name)


def stage_alert():
    return DraftAlert(
        record_id="fictional-notice",
        source_id="FDA_US",
        source_org="U.S. FDA",
        source_country="United States",
        source_url="https://www.fda.gov/example-medicine-notice",
        product_name="Dasatinib",
        affected_product=AffectedProduct(name="Dasatinib Tablets 100 mg", source_url="https://www.fda.gov/example-medicine-notice"),
        publish_date=date.today().isoformat(),
        scraped_at=publication.now().isoformat(),
        reason="Fictional recall notice.",
        manufacturer="Example Manufacturer",
    )


def test_approval_correction_and_withdrawal(product_client):
    client, admin, researcher = product_client
    alert = stage_alert()
    assert publication.stage_draft(alert)
    assert not publication.stage_draft(alert)
    assert client.get("/api/alerts/fictional-notice").status_code == 404
    assert (
        client.post("/api/review/fictional-notice/approve", headers=researcher).status_code == 403
    )

    response = client.post("/api/review/fictional-notice/approve", headers=admin)
    assert response.status_code == 200, response.text
    assert client.get("/api/alerts/fictional-notice").json()["product_name"] == alert.product_name
    assert client.get("/api/alerts", params={"q": "Dasatinib", "from": alert.publish_date}).json()["total"] == 1
    assert not publication.stage_draft(alert)

    base = "/api/admin/product/alerts/fictional-notice"
    assert client.post(base + "/correction", headers=admin).status_code == 200
    assert (
        client.patch(
            "/api/review/fictional-notice", headers=admin, json={"reason": "Corrected"}
        ).status_code
        == 200
    )
    assert client.get("/api/alerts/fictional-notice").json()["reason"] == alert.reason
    assert client.post("/api/review/fictional-notice/approve", headers=admin).status_code == 200
    assert client.get("/api/alerts/fictional-notice").json()["reason"] == "Corrected"

    assert (
        client.post(
            base + "/withdraw", headers=admin, json={"reason": "Withdrawn in test"}
        ).status_code
        == 200
    )
    assert client.get("/api/alerts/fictional-notice").status_code == 404
    assert [row["action"] for row in client.get(base + "/history", headers=admin).json()] == [
        "approved",
        "correction_requested",
        "approved",
        "withdrawn",
    ]
    assert (
        client.get("/api/admin/product/publication/history", headers=admin).json()[0]["status"]
        == "withdrawn"
    )


def test_mongo_approval_blocks_unrelated_or_unresolved_evidence(product_client):
    client, admin, _ = product_client
    for name in ("Propranolol 60 mg Capsules", "Unidentified product"):
        alert = stage_alert()
        alert.product_name = name
        alert.affected_product = AffectedProduct(name=name, source_url=alert.source_url)
        assert publication.stage_draft(alert)
        response = client.post("/api/review/fictional-notice/approve", headers=admin)
        assert response.status_code == 422
        assert "Oncology eligibility" in response.json()["detail"]
        assert client.get("/api/alerts/fictional-notice").status_code == 404


def test_fda_drafts_preserve_public_id_when_another_pack_uses_the_same_event_id(product_client):
    client, admin, _ = product_client
    original = stage_alert()
    original.affected_product.source_key = "D-0002-2027"
    original.affected_product.batches = ["ORIGINAL"]
    assert publication.stage_draft(original)
    assert client.post("/api/review/fictional-notice/approve", headers=admin).status_code == 200

    new_pack = original.model_copy(deep=True)
    new_pack.affected_product.source_key = "D-0001-2027"
    new_pack.affected_product.batches = ["SEPARATE"]
    assert publication.stage_draft(new_pack)
    original.record_id = "recomputed-id"
    assert not publication.stage_draft(original)
    rows = list(publication.review_records().find())
    assert {row["source_product_key"] for row in rows} == {"D-0001-2027", "D-0002-2027"}
    approved = publication.review_records().find_one({"_id": "fictional-notice"})
    assert approved["published_affected_product"]["batches"] == ["ORIGINAL"]
    assert approved["status"] == "approved"


def test_match_requires_evidence_and_an_active_partner_agreement(product_client):
    client, admin, researcher = product_client
    assert publication.stage_draft(stage_alert())
    assert client.post("/api/review/fictional-notice/approve", headers=admin).status_code == 200
    base = "/api/admin/product"
    agreement = {
        "organisation": "Test Regulator",
        "agreement_reference": "test",
        "data_owner": "Test Regulator",
        "permitted_use": "Display verified registry identity",
        "allow_public_matches": True,
        "country": "Ghana",
        "status": "active",
        "signed_on": date.today().isoformat(),
    }
    response = client.post(base + "/partners", headers=admin, json=agreement)
    assert response.status_code == 201, response.text
    agreement_id = response.json()["id"]
    identity = {
        "brand": "Dasatinib",
        "licence_holder": "Example Holder",
        "manufacturer": "Example Manufacturer",
        "strength": "100 mg",
        "dosage_form": "Capsule",
    }
    registration = {
        **identity,
        "agreement_id": agreement_id,
        "country": "Ghana",
        "registration_number": "example-1",
        "registry_url": "https://fdaghana.gov.gh/example-registration",
        "checked_on": date.today().isoformat(),
    }
    response = client.put(base + "/registrations", headers=admin, json=registration)
    assert response.status_code == 200, response.text
    search = base + "/registrations/search"
    params = {"country": "GH", "q": "dasatinib"}
    assert client.get(search, params=params, headers=researcher).status_code == 403
    (found,) = client.get(search, params=params, headers=admin).json()
    assert found["id"] == response.json()["id"]
    assert {field: found[field] for field in identity} == identity
    assert {"agreement_id", "updated_by"}.isdisjoint(found)
    assert client.get(search, params={**params, "country": "Canada"}, headers=admin).json() == []
    assert client.get(search, params={**params, "q": ".*"}, headers=admin).json() == []
    assert client.get(search, params={**params, "q": "example-1"}, headers=admin).json() == [found]
    preserve_url = base + "/registrations?preserve_existing=true"
    reused = client.put(preserve_url, headers=admin, json={**registration, "agreement_id": None})
    assert reused.json() == response.json()
    conflict = client.put(preserve_url, headers=admin, json={**registration, "strength": "150 mg"})
    assert conflict.status_code == 409
    stored = mongo.collection(product.REGISTRATIONS).find_one({"_id": response.json()["id"]})
    assert stored["agreement_id"] == agreement_id
    assert stored["strength"] == identity["strength"]
    match = {
        **identity,
        "registration_id": response.json()["id"],
        "evidence_url": "https://www.fda.gov/example-evidence",
        "review_notes": "Official identity fields agree.",
        "evidence_confirmed": True,
    }
    path = base + "/alerts/fictional-notice/registrations"
    assert client.put(path, headers=admin, json={**match, "strength": "150 mg"}).status_code == 422
    alert = stage_alert().model_dump()
    for source_country in ("", registration["country"]):
        with pytest.raises(HTTPException) as rejected:
            product.confirm_match(
                {**alert, "source_country": source_country},
                MatchConfirmation.model_validate(match),
                "admin",
            )
        assert rejected.value.status_code == 422

    response = client.put(path, headers=admin, json=match)
    assert response.status_code == 200, response.text
    published = "/api/alerts/fictional-notice/registrations"
    (result,) = client.get(published).json()
    assert {field: result[field] for field in identity} == identity
    assert result["registry_url"] == registration["registry_url"]
    assert result["registration_number"] == registration["registration_number"]
    assert result["checked_on"] == registration["checked_on"]
    assert result["confirmed_at"]
    assert {"evidence_url", "review_notes", "confirmed_by", "agreement_id"}.isdisjoint(result)
    assert product.visible_matches({**alert, "source_country": "Canada"}) == []
    assert (
        client.put(
            base + f"/partners/{agreement_id}", headers=admin, json={**agreement, "status": "ended"}
        ).status_code
        == 200
    )
    assert client.get(published).json() == []


def test_private_flag_handoff_and_independent_contact_preferences(product_client):
    client, admin, researcher = product_client
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X4E8AAAAASUVORK5CYII="
    )
    form = {
        "request_id": str(uuid4()),
        "product_name": "Fictional Medicine X",
        "batch": "QA1",
        "country": "Ghana",
        "observation": "Damaged pack.",
        "product_only_confirmed": True,
        "photos": [{"mime_type": "image/png", "data": base64.b64encode(png).decode()}],
    }
    assert client.post("/api/concerns", json={**form, "patient_name": "Fixture"}).status_code == 422
    reply = client.post("/api/concerns", json=form)
    assert reply.status_code == 201, reply.text
    assert reply.headers["cache-control"] == "private, no-store"
    body = reply.json()
    assert client.post("/api/concerns", json=form).json() == body
    assert mongo.collection(product.PRIVATE_FLAGS).count_documents({}) == 1
    assert body["handoff"]["url"].endswith("/patient.php")
    assert "Batch: QA1" in body["handoff"]["summary"]
    base = "/api/admin/product/concerns"
    assert client.get(base).status_code == 401
    assert client.get(base, headers=researcher).status_code == 403
    assert "photos" not in client.get(base, headers=admin).json()[0]
    photo_path = f"{base}/{body['reference']}/photos/0"
    assert client.get(photo_path, headers=researcher).status_code == 403
    photo = client.get(photo_path, headers=admin)
    assert photo.content == png and photo.headers["content-disposition"].startswith("attachment;")

    profile = {
        "receipt": body["receipt"],
        "profession": "Pharmacist",
        "country": "Ghana",
        "practice_setting": "Hospital",
        "email": "person@example.com",
        "product_alerts": True,
    }
    profile_path = f"/api/concerns/{body['reference']}/profile"
    assert client.post(profile_path, json={**profile, "receipt": "x" * 64}).status_code == 404
    assert client.post(profile_path, json=profile).status_code == 200
    row = client.get(base, headers=admin).json()[0]
    assert row["profile"]["product_alerts"]
    assert not row["profile"]["flag_follow_up"] and not row["profile"]["survey_invites"]


def test_scheduled_intake_records_failure_and_queues_without_publishing(
    product_client, monkeypatch
):
    from src.pipeline.flows import ingest

    client, admin, _ = product_client
    monkeypatch.setenv("PIPELINE_REVIEW_STORE", "mongo")
    monkeypatch.setattr(
        ingest.settings,
        "load_sources",
        lambda: [
            {"id": "FDA_US", "org": "U.S. FDA"},
            {"id": "FDA_GH", "org": "Ghana FDA"},
        ],
    )
    alert = stage_alert()

    def collect(source):
        if source["id"] == "FDA_GH":
            raise RuntimeError("Fixture source failed")
        return [alert.model_copy(), alert.model_copy()]

    monkeypatch.setattr(ingest, "process_source", collect)
    result = ingest.run_ingest()
    assert result == {"approved": 0, "review": 1, "errors": 1, "unavailable": 0, "sources": 2}
    assert ingest.run_ingest()["review"] == 0
    assert client.get("/api/alerts/fictional-notice").status_code == 404
    pending = client.get("/api/review/pending", headers=admin).json()
    assert [row["record_id"] for row in pending["items"]] == ["fictional-notice"]
    sources = {row["id"]: row for row in client.get("/api/coverage").json()}
    assert sources["FDA_US"]["last_success_at"]
    assert sources["FDA_GH"]["last_result"] == "failed"


def test_screened_notices_are_readable_without_resetting_rejected_records(product_client):
    client, admin, _ = product_client
    product_name = "Vacunas individualizadas de alergia"
    alert = stage_alert()
    alert.product_name = product_name
    alert.affected_product = AffectedProduct(name=product_name, source_url=alert.source_url)
    assert publication.stage_draft(alert, screened=True)
    assert not publication.stage_draft(alert, screened=True)

    queue = "/api/review/pending"
    assert client.get(queue, headers=admin).json()["items"] == []
    (archived,) = client.get(f"{queue}?include_screened=true", headers=admin).json()["items"]
    assert archived["status"] == "screened"
    assert archived["oncology_eligibility"] == "excluded"
    assert client.get(f"/api/review/{alert.record_id}", headers=admin).status_code == 200
    assert client.post(f"/api/review/{alert.record_id}/approve", headers=admin).status_code == 404

    previous = stage_alert().model_copy(update={"record_id": "previously-rejected"})
    assert publication.stage_draft(previous)
    assert publication.change_status(previous.record_id, "rejected", "test-reviewer")
    assert not publication.stage_draft(previous, screened=True)
    assert publication.review_records().find_one({"_id": previous.record_id})["status"] == "rejected"
