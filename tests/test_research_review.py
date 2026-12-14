from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.core.settings import ADMIN_ROLE
from apps.api.dependencies import current_user
from apps.api.routers.workspace import router
from apps.api.schemas.auth import SessionUser
from apps.api.services import grounded_ai, notice_summary, research

DRAFT = {
    "record_id": "pending-draft",
    "source_id": "fixture",
    "product_name": "Fixture medicine",
    "source_org": "Fixture regulator",
    "source_url": "https://example.org/notice",
    "scraped_at": "2026-12-01T00:00:00+00:00",
    "status": "pending",
    "extraction_method": "fixture",
    "validation_errors": ["missing reason"],
    "matched_inns": ["fixture"],
    "photos": ["private data"],
}


def _client(role):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[current_user] = lambda: SessionUser(
        id="fixture-user", name="Fixture", email="fixture@example.org", role=role,
    )
    return TestClient(app)


def test_pending_research_is_admin_only():
    with _client("user") as client, patch.object(research.review, "pending") as pending, \
            patch.object(research.review, "pending_item") as pending_item, \
            patch.object(research.alerts, "evidence", return_value=[]), \
            patch.object(grounded_ai.settings, "ai_enabled", return_value=False):
        denied = client.post("/api/research/ask", json={
            "question": "Summarize this notice.", "review_record_id": DRAFT["record_id"],
        })
        allowed = client.post("/api/research/ask", json={"question": "What is in the review queue?"})
        detail = client.get(f'/api/review/{DRAFT["record_id"]}')
        summary = client.post(f'/api/review/{DRAFT["record_id"]}/summary')
    assert denied.status_code == 403
    assert allowed.status_code == 200
    assert detail.status_code == 403
    assert summary.status_code == 403
    pending.assert_not_called()
    pending_item.assert_not_called()


def test_disabled_publication_explains_why_approval_is_blocked_but_allows_reject():
    with (
        _client(ADMIN_ROLE) as client,
        patch.object(research.review, "_use_mongo", return_value=True),
        patch.object(research.review.publication, "enabled", return_value=False),
        patch.object(research.review.publication, "change_status", return_value=True) as save,
    ):
        approve = client.post('/api/review/pending-draft/approve')
        reject = client.post('/api/review/pending-draft/reject')
    assert approve.status_code == 409
    assert "Live publication is disabled" in approve.json()["detail"]
    assert reject.status_code == 200
    save.assert_called_once_with("pending-draft", "rejected", "fixture-user")


def test_review_summary_uses_official_notice_evidence():
    url = "https://www.gov.uk/drug-device-alerts/fixture"
    draft = {**DRAFT, "source_id": "MHRA_UK", "source_url": url}
    source = b"<main><article><p>Only batch ABC123 is affected.</p><p>Stop supplying it.</p></article></main>"
    payload = {"overview": "The notice covers batch ABC123.", "instructions": "Stop supplying batch ABC123."}
    provider = SimpleNamespace(explain_timeout=10)
    with (
        _client(ADMIN_ROLE) as client,
        patch.object(research.review, "pending_item", return_value=draft),
        patch.object(notice_summary.settings, "ai_enabled", return_value=True),
        patch.object(notice_summary, "_read_source", return_value=("text/html", source)) as read,
        patch.object(notice_summary, "active_provider", return_value=provider),
        patch.object(notice_summary, "generate_json_with_failover", return_value=(provider, payload)) as generate,
    ):
        response = client.post(f'/api/review/{DRAFT["record_id"]}/summary')
    assert response.status_code == 200
    assert response.json() == {
        "generated": True, "source_scope": "official_source", "source_url": url,
        **payload, "affected": None, "uncertainty": None, "oncology_context": None,
    }
    read.assert_called_once_with(url)
    prompt = generate.call_args.args[0]
    assert "Only batch ABC123 is affected." in prompt
    assert "private data" not in prompt


def test_review_summary_retries_in_english_after_a_provider_failure():
    url = "https://localizador.aemps.es/localizador/localizador.do?metodo=detalleDocumento&idDoc=fixture"
    spanish = "Retirada del mercado de los lotes afectados por posible contaminación."
    draft = {
        **DRAFT, "source_id": "AEMPS_ES", "source_url": url, "reason": spanish,
        "affected_product": {"name": "Fixture medicine", "batches": ["000123/k", "000124/k"]},
    }
    provider = SimpleNamespace(explain_timeout=30)
    payload = {
        "overview": "The Spanish regulator published a recall due to possible contamination.",
        "affected": "The recall covers specific lots.",
        "instructions": "Withdraw the affected stock.",
    }
    with (
        _client(ADMIN_ROLE) as client,
        patch.object(research.review, "pending_item", return_value=draft),
        patch.object(notice_summary.settings, "ai_enabled", return_value=True),
        patch.object(notice_summary, "_official_evidence", return_value=(url, spanish, False)),
        patch.object(notice_summary, "active_provider", return_value=provider),
        patch.object(notice_summary, "generate_json_with_failover", side_effect=[
            notice_summary.ProviderError("test timeout"), (provider, payload),
        ]) as generate,
    ):
        response = client.post(f'/api/review/{DRAFT["record_id"]}/summary')
    assert response.status_code == 200
    result = response.json()
    assert result["generated"] is True
    assert result["source_scope"] == "official_source"
    assert result["source_url"] == url
    assert result["overview"] == payload["overview"]
    assert result["instructions"] == payload["instructions"]
    assert result["affected"].endswith("Recorded batches: 000123/k, 000124/k")
    assert generate.call_count == 2
    retry = generate.call_args
    assert "plain English" in retry.args[0]
    assert spanish in retry.args[0]
    assert retry.kwargs["timeout"] <= provider.explain_timeout


def test_indirect_context_requires_the_quoted_evidence_and_cannot_override_direct_review():
    source_url = "https://www.gov.uk/drug-device-alerts/fixture"
    draft = {**DRAFT, "source_url": source_url}
    passage = "For bowel preparation before colonoscopy."
    provider = SimpleNamespace(explain_timeout=10)
    payload = {
        "overview": "Fixture recall.",
        "oncology_context": {"remark": "Used for diagnostic preparation.", "evidence_quote": passage},
    }
    with (
        patch.object(notice_summary.settings, "ai_enabled", return_value=True),
        patch.object(notice_summary, "_official_evidence", return_value=(source_url, passage, False)),
        patch.object(notice_summary, "active_provider", return_value=provider),
        patch.object(notice_summary, "generate_json_with_failover", return_value=(provider, payload)),
    ):
        assert notice_summary.summarize(draft)["oncology_context"] == {
            "remark": "Used for diagnostic preparation.", "source_url": source_url,
        }
        assert notice_summary.summarize({**draft, "oncology_eligibility": "eligible"})["oncology_context"] is None
        payload["oncology_context"]["evidence_quote"] = "A passage absent from the registered evidence."
        assert notice_summary.summarize(draft)["oncology_context"] is None


def test_medicine_use_is_grounded_in_the_matched_nci_reference():
    url = "https://www.cancer.gov/about-cancer/treatment/drugs/fixture"
    draft = {
        **DRAFT, "oncology_eligibility": "eligible",
        "eligibility_evidence": ["https://example.org/about-cancer/treatment/drugs/fixture", url],
    }
    passage = "Fixture medicine is approved to treat condition A."
    unrelated = "Condition B is mentioned outside the indication section."
    source = f'<section aria-labelledby="use-in-cancer"><p>{passage}</p></section><p>{unrelated}</p>'
    payload = {
        "overview": "Fixture recall.",
        "medicine_use": {"remark": "It is used to treat condition A.", "evidence_quote": passage},
    }
    provider = SimpleNamespace(explain_timeout=10)
    with (
        _client(ADMIN_ROLE) as client,
        patch.object(research.review, "pending_item", return_value=draft),
        patch.object(notice_summary.settings, "ai_enabled", return_value=True),
        patch.object(notice_summary, "_read_source", return_value=("text/html", source.encode())) as read,
        patch.object(notice_summary, "active_provider", return_value=provider),
        patch.object(notice_summary, "generate_json_with_failover", return_value=(provider, payload)) as generate,
    ):
        endpoint = f'/api/review/{DRAFT["record_id"]}/summary'
        response = client.post(endpoint)
        assert response.json()["medicine_use"] == {"remark": payload["medicine_use"]["remark"], "source_url": url}
        read.assert_called_once_with(url, media_types=("text/html",))
        assert passage in generate.call_args.args[0]
        assert unrelated not in generate.call_args.args[0]
        payload["medicine_use"]["evidence_quote"] = unrelated
        response = client.post(endpoint)
        assert response.json()["generated"] is True
        assert "medicine_use" not in response.json()
        payload["medicine_use"]["evidence_quote"] = "Too short"
        response = client.post(endpoint)
        assert response.json()["generated"] is True
        assert "medicine_use" not in response.json()


def test_review_summary_does_not_fetch_an_unconfigured_host():
    draft = {**DRAFT, "source_id": "MHRA_UK", "reason": "Saved reason", "more_info": "Saved lot list"}
    with (
        patch.object(notice_summary.settings, "ai_enabled", return_value=True),
        patch.object(notice_summary, "_read_source") as read,
        patch.object(notice_summary, "active_provider", return_value=SimpleNamespace(explain_timeout=10)),
        patch.object(notice_summary, "generate_json_with_failover", return_value=(None, {})),
    ):
        result = notice_summary.summarize(draft)
    read.assert_not_called()
    assert result["source_scope"] == "saved_record"
    assert result["overview"] == "Saved reason"
    assert result["affected"] == "Saved lot list"
    assert result["generated"] is False


def test_selected_draft_guidance_is_available_without_provider():
    with _client(ADMIN_ROLE) as client, \
            patch.object(research.review, "pending_item", side_effect=[DRAFT, research.review.NotFound("missing")]), \
            patch.object(research.alerts, "evidence", return_value=[]), \
            patch.object(grounded_ai.settings, "ai_enabled", return_value=False):
        response = client.post("/api/research/ask", json={
            "question": "What should I verify before publishing?", "review_record_id": DRAFT["record_id"],
        })
        missing = client.post("/api/research/ask", json={
            "question": "Summarize this notice.", "review_record_id": "no-longer-pending",
        })
    assert response.status_code == 200
    assert missing.status_code == 404
    answer = response.json()
    assert "Fixture medicine" in answer["answer"]
    assert "missing reason" in answer["answer"]
    assert "private data" not in str(answer)
    assert answer["source_links"] == [{
        "title": "Fixture medicine", "url": "https://example.org/notice", "status": "Pending review",
    }]


def test_admin_provider_receives_selected_draft_and_relevant_published_notice():
    recent = [{"product_name": "Unrelated", "source_org": "Fixture regulator"}] * 20
    match = {"product_name": "Pembrolizumab", "source_org": "Fixture regulator"}
    draft = {**DRAFT, "product_name": "Pembrolizumab", "more_info": "Test pack details"}
    provider = SimpleNamespace(name="fixture", model="fixture-model")
    payload = {"answer": "Verify the package details.", "evidence_used": [], "limitations": ["Test evidence"]}
    with patch.object(research.alerts, "evidence", return_value=[*recent, match]), \
            patch.object(research.review, "pending_item", return_value=draft), \
            patch.object(grounded_ai.settings, "ai_enabled", return_value=True), \
            patch.object(grounded_ai, "generate_json_with_failover", return_value=(provider, payload)) as generate:
        answer = research.answer("What should I check for pembrolizumab before approval?", can_review=True,
                                 review_record_id=draft["record_id"])
    prompt = generate.call_args.args[0]
    assert answer["answer"] == payload["answer"]
    assert '"published_records": [{"product_name": "Pembrolizumab"' in prompt
    assert "missing reason" in prompt and "Test pack details" in prompt
    assert "private data" not in prompt


def test_follow_up_uses_the_same_draft_and_bounded_conversation():
    draft = {**DRAFT, "more_info": "Lot CURRENT-42"}
    provider = SimpleNamespace(name="fixture", model="fixture-model")
    prior = {"question": "What is flagged here?", "answer": "Check the lot number."}
    answer = {"answer": "Check lot CURRENT-42.", "evidence_used": [], "limitations": ["Draft"]}
    with _client(ADMIN_ROLE) as client, \
            patch.object(research.review, "pending_item", return_value=draft) as pending_item, \
            patch.object(research.review, "pending") as pending_queue, \
            patch.object(research.alerts, "evidence", return_value=[{"product_name": "Other", "source_org": "Other FDA"}]), \
            patch.object(grounded_ai.settings, "ai_enabled", return_value=True), \
            patch.object(grounded_ai, "generate_json_with_failover", return_value=(provider, answer)) as generate:
        detail = client.get(f'/api/review/{draft["record_id"]}')
        request = {"question": "Which one?", "review_record_id": draft["record_id"], "history": [prior]}
        response = client.post("/api/research/ask", json=request)
        too_long = client.post("/api/research/ask", json={**request, "history": [prior] * 7})

    assert detail.status_code == 200 and detail.json()["product_name"] == draft["product_name"]
    assert "photos" not in detail.json()
    assert response.status_code == 200 and response.json()["answer"] == answer["answer"]
    assert too_long.status_code == 422
    assert [call.args for call in pending_item.call_args_list] == [(draft["record_id"],)] * 2
    pending_queue.assert_not_called()
    prompt = generate.call_args.args[0]
    assert '"published_records": []' in prompt
    assert "CURRENT-42" in prompt
    assert '"conversation_context": [{"question": "What is flagged here?", "answer": "Check the lot number."}]' in prompt


def test_fda_summary_uses_the_exact_official_record_when_ai_is_unavailable():
    recall = "D-0123-2027"
    draft = {
        **DRAFT,
        "source_id": "FDA_US",
        "source_url": "https://www.fda.gov/safety/recalls-market-withdrawals-safety-alerts",
        "source_product_key": recall,
        "source_country": "Firm location",
    }
    rows = {"results": [{
        "recall_number": recall,
        "reason_for_recall": "cGMP Deviations.",
        "code_info": "Lot 23-X",
        "product_description": "Fixture 100 mg capsules, Manufacturer & Distributor: Example Inc.",
        "product_quantity": "40 bottles",
        "distribution_pattern": "Nationwide in the USA.",
        "classification": "Class II",
        "recalling_firm": "Example Inc.",
        "voluntary_mandated": "Voluntary: Firm initiated",
        "recall_initiation_date": "20261110",
        "status": "Ongoing",
    }]}
    import json

    with (
        patch.object(notice_summary.settings, "ai_enabled", return_value=True),
        patch.object(notice_summary, "_read_source", return_value=("application/json", json.dumps(rows))) as read,
        patch.object(notice_summary, "active_provider", return_value=SimpleNamespace(explain_timeout=10)),
        patch.object(
            notice_summary, "generate_json_with_failover",
            side_effect=notice_summary.ProviderError("test unavailable"),
        ),
    ):
        result = notice_summary.summarize(draft)
    read.assert_called_once_with(notice_summary.fda_recall_data_url(recall))
    assert result["source_scope"] == "official_source"
    assert result["source_url"] == notice_summary.fda_recall_data_url(recall)
    assert result["generated"] is False
    assert "current good manufacturing practice" in result["overview"]
    assert "voluntarily began" in result["overview"]
    assert "Lot 23-X" in result["affected"] and "40 bottles" in result["affected"]
    assert "Firm location" not in result["distribution"]
    assert result["distribution"] == "Nationwide in the USA."
    assert result["instructions"] is None


def test_pdf_notice_reads_details_after_page_six_and_marks_incomplete_text():
    pages = [SimpleNamespace(extract_text=lambda: "Earlier section")] * 6
    pages += [
        SimpleNamespace(extract_text=lambda: "Lote final sobre el que se informa."),
        SimpleNamespace(extract_text=lambda: ""),
    ]
    with patch.object(notice_summary, "PdfReader", return_value=SimpleNamespace(pages=pages)):
        text, partial = notice_summary._pdf_notice(b"fixture")
    assert "Page 7\nLote final" in text
    assert partial
