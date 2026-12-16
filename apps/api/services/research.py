"""Assemble the notice evidence available to the signed-in workspace user."""

from __future__ import annotations

import logging
import re
from collections import Counter
from typing import Any
from urllib.parse import urlsplit

from pymongo.errors import PyMongoError

from ..core import settings
from ..db import mongo
from . import alerts, review
from .grounded_ai import answer_research_question
from .insights import publication_range
from .source_links import fda_enforcement_record

logger = logging.getLogger(__name__)
REVIEW_QUESTION = re.compile(
    r"\b(?:review|pending|drafts?|queue|approve|approval|reject(?:ion)?|publish(?:ing)?|triage|validation)\b",
    re.I,
)
COMMON_WORDS = frozenset(
    "about alerts answer available can check collection could date dates does earliest entries explain "
    "find first from give have information know last latest list medicine medicines most need notice notices "
    "often products published records registered report reporting should show some status tell that their them "
    "these they this those using want what when where which with would".split()
)
REVIEW_FIELDS = (
    "record_id", "product_name", "source_id", "source_org", "source_country", "source_url", "publish_date",
    "reason", "matched_inns", "validation_errors", "source_recall_number", "manufacturer", "distributor",
)


def _ranked_matches(records: list[dict[str, Any]], question: str) -> list[dict[str, Any]]:
    words = set(re.findall(r"[\w-]+", question.casefold()))
    terms = {word for word in words if len(word) >= 4 and word not in COMMON_WORDS}
    if not terms:
        return []

    def score(record):
        name = (record.get("product_name") or "").casefold()
        identity = " ".join([
            name, str(record.get("record_id") or ""), str(record.get("source_recall_number") or ""),
            " ".join(record.get("matched_inns") or []),
        ]).casefold()
        source = " ".join(
            str(record.get(key) or "") for key in ("source_org", "source_country", "publish_date", "reason")
        ).casefold()
        identity_words = set(re.findall(r"[\w-]+", identity))
        source_words = set(re.findall(r"[\w-]+", source))
        return 4 * len(terms & identity_words) + len(terms & source_words)

    scored = [(score(record), record) for record in records]
    return [record for rank, record in sorted(scored, key=lambda entry: entry[0], reverse=True) if rank]


def _draft_evidence(item: dict) -> dict:
    entry = {key: item.get(key) for key in REVIEW_FIELDS}
    entry["reason"] = str(entry["reason"] or "")[:1000]
    entry["product_details"] = str(item.get("more_info") or "")[:1400]
    return entry


def _review_context(question: str, selected_id: str | None) -> dict[str, Any]:
    if selected_id:
        return {
            "available": True,
            "selected_record_id": selected_id,
            "items": [_draft_evidence(review.pending_item(selected_id))],
        }

    try:
        queue = review.pending()["items"]
    except (PyMongoError, mongo.NotConfigured):
        logger.warning("Could not read research review context", exc_info=True)
        return {"available": False, "items": []}

    ordered = sorted(queue, key=lambda row: row.get("publish_date") or "", reverse=True)
    candidates = _ranked_matches(ordered, question) or ordered
    return {
        "available": True,
        "total_pending": len(queue),
        "flagged_drafts": sum(bool(row.get("validation_errors")) for row in queue),
        "validation_issues": dict(Counter(
            issue for row in queue for issue in (row.get("validation_errors") or [])
        )),
        "items": [_draft_evidence(item) for item in candidates[: settings.EVIDENCE_RECORD_LIMIT]],
    }


def _source_links(records: list[dict[str, Any]], status: str) -> list[dict[str, str]]:
    links = []
    for record in records[: settings.EVIDENCE_RECORD_LIMIT]:
        url = record.get("source_url") or ""
        try:
            address = urlsplit(url)
        except ValueError:
            continue
        if address.scheme in {"https", "http"} and address.hostname:
            recall_number, fallback = fda_enforcement_record(record.get("source_id"), url)
            links.append({
                "title": record.get("product_name") or "Regulator notice",
                "url": fallback if recall_number and fallback else url,
                "status": status,
            })
    return links


def answer(
    question: str, *, can_review: bool = False, review_record_id: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    records = alerts.evidence()
    publication_start, publication_end = publication_range(records)
    matches = _ranked_matches(records, question)
    summary = {
        "records": len(records),
        "publication_start": publication_start,
        "publication_end": publication_end,
        "reporting_regulators": sorted({record["source_org"] for record in records if record.get("source_org")}),
        "recorded_country_values": sorted(
            {record["source_country"] for record in records if record.get("source_country")}
        ),
        "matched_records": len(matches),
    }
    context = None
    if can_review and (review_record_id or REVIEW_QUESTION.search(question)):
        context = _review_context(question, review_record_id)
    if context and review_record_id:
        selected = context["items"][0]
        product = selected.get("product_name") or ""
        relevant = _ranked_matches(records, product) if product else []
    else:
        relevant = matches or records
    response = answer_research_question(
        question, records, summary, relevant=relevant, review_context=context,
        history=history if context and review_record_id else None,
    )
    if context is not None:
        sources = _source_links(context["items"], "Pending review")
        if response["enabled"] and not review_record_id:
            sources += _source_links(relevant[:3], "Published")
    else:
        sources = _source_links(relevant, "Published")
    return {**response, "source_links": sources}
