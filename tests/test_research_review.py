from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.core.settings import ADMIN_ROLE
from apps.api.dependencies import current_user
from apps.api.routers.workspace import router
from apps.api.schemas.auth import SessionUser
from apps.api.services import grounded_ai, research

DRAFT = {
    "record_id": "pending-draft",
    "product_name": "Fixture medicine",
    "source_org": "Fixture regulator",
    "source_url": "https://example.org/notice",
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
            patch.object(research.alerts, "evidence", return_value=[]), \
            patch.object(grounded_ai.settings, "ai_enabled", return_value=False):
        denied = client.post("/api/research/ask", json={
            "question": "Summarize this notice.", "review_record_id": DRAFT["record_id"],
        })
        allowed = client.post("/api/research/ask", json={"question": "What is in the review queue?"})
    assert denied.status_code == 403
    assert allowed.status_code == 200
    pending.assert_not_called()


def test_selected_draft_guidance_is_available_without_provider():
    with _client(ADMIN_ROLE) as client, \
            patch.object(research.review, "pending", return_value={"items": [DRAFT]}), \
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
            patch.object(research.review, "pending", return_value={"items": [draft]}), \
            patch.object(grounded_ai.settings, "ai_enabled", return_value=True), \
            patch.object(grounded_ai, "generate_json_with_failover", return_value=(provider, payload)) as generate:
        answer = research.answer("What should I check for pembrolizumab before approval?", can_review=True,
                                 review_record_id=draft["record_id"])
    prompt = generate.call_args.args[0]
    assert answer["answer"] == payload["answer"]
    assert '"published_records": [{"product_name": "Pembrolizumab"' in prompt
    assert "missing reason" in prompt and "Test pack details" in prompt
    assert "private data" not in prompt
