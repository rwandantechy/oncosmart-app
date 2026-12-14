"""Run every enabled source: collect → extract → validate → route."""

from __future__ import annotations

import logging
import os
from collections import Counter
from typing import Any

from requests import ConnectTimeout, HTTPError

from src.pipeline import settings
from src.pipeline.collectors.api import collect_api
from src.pipeline.collectors.browser import collect_browser_page
from src.pipeline.collectors.existing import run_existing_scraper
from src.pipeline.collectors.regulator_notices import collect_regulator_notices
from src.pipeline.collectors.scrapy_runner import collect_with_scrapy
from src.pipeline.extract.api_map import map_api_payload
from src.pipeline.extract.page_text import draft_from_page_text
from src.pipeline.models import DraftAlert
from src.pipeline.review.service import retain_screened, route_alert
from src.pipeline.validate.checks import validate_alert
from src.scrapers.eligibility import publication_decision

logger = logging.getLogger(__name__)


def process_source(source: dict[str, Any]) -> list[DraftAlert]:
    kind = (source.get("kind") or "").strip().lower()
    source_id = source.get("id") or ""
    source_org = source.get("org") or source_id

    if kind == "existing_scraper":
        alerts = run_existing_scraper(source.get("scraper") or "")
        return [
            alert if isinstance(alert, DraftAlert) else
            DraftAlert.from_drug_alert(alert, extraction_method="existing_scraper")
            for alert in alerts
        ]

    if kind == "regulator_notices":
        return collect_regulator_notices(source)

    if kind == "api":
        capture, payload = collect_api(
            source_id=source_id,
            source_org=source_org,
            url=source.get("url") or "",
            params=source.get("params") or {},
        )
        return map_api_payload(
            payload,
            source_id=source_id,
            source_org=source_org,
            source_url=capture.source_url,
            field_map=source.get("field_map") or {},
            results_path=source.get("results_path") or "results",
            raw_path=capture.body_path,
        )

    if kind == "browser":
        capture, html = collect_browser_page(
            source_id=source_id,
            source_org=source_org,
            url=source.get("url") or "",
        )
        return [
            draft_from_page_text(
                text=html,
                source_id=source_id,
                source_org=source_org,
                source_url=capture.source_url,
                raw_path=capture.body_path,
            )
        ]

    if kind == "scrapy":
        items = collect_with_scrapy(
            source_id=source_id,
            source_org=source_org,
            url=source.get("url") or "",
        )
        drafts: list[DraftAlert] = []
        for item in items:
            text = " ".join(
                part for part in [item.get("title"), item.get("body")] if part
            )
            drafts.append(
                draft_from_page_text(
                    text=text,
                    source_id=source_id,
                    source_org=source_org,
                    source_url=item.get("source_url") or source.get("url") or "",
                )
            )
        return drafts

    raise ValueError(
        f"Unknown source kind {kind!r} for {source_id}. "
        "Use existing_scraper, regulator_notices, api, browser, or scrapy."
    )


def _collect_with_connect_retry(source: dict[str, Any]) -> list[DraftAlert]:
    try:
        return process_source(source)
    except ConnectTimeout:
        if not source.get("retry_connect_timeout"):
            raise
        logger.warning("Source %s connection timed out; retrying once", source["id"])
        return process_source(source)


def run_ingest() -> dict[str, int]:
    from apps.api.db import mongo
    from apps.api.services import publication

    sources = settings.load_sources()
    review_store = os.getenv("PIPELINE_REVIEW_STORE", "sqlite")
    if review_store not in {"sqlite", "mongo"}:
        raise ValueError("PIPELINE_REVIEW_STORE must be sqlite or mongo")
    use_mongo = review_store == "mongo"
    if use_mongo:
        mongo.client().admin.command("ping")
        publication.review_records().create_index("status")

    seen: set[str] = set()
    summary = {"approved": 0, "review": 0, "errors": 0, "unavailable": 0, "sources": 0}
    for source in sources:
        summary["sources"] += 1
        source_id = source["id"]
        started = publication.now()
        collected = False
        try:
            drafts = _collect_with_connect_retry(source)
            collected = True
            staged = 0
            outcomes = Counter()
            with_product = with_batches = duplicates = 0
            for draft in drafts:
                if draft.record_id in seen:
                    duplicates += 1
                    continue
                seen.add(draft.record_id)
                if draft.affected_product:
                    with_product += 1
                    with_batches += bool(draft.affected_product.batches)
                checked = validate_alert(draft)
                decision = publication_decision(checked.model_dump())
                outcomes[decision.status] += 1
                if decision.status == "excluded":
                    if use_mongo:
                        publication.stage_draft(checked, screened=True)
                    else:
                        retain_screened(checked)
                    continue
                if use_mongo:
                    staged += int(publication.stage_draft(checked))
                else:
                    bucket = route_alert(checked)
                    summary[bucket] += 1
            logger.info(
                "Source %s: collected=%d duplicates=%d with_product=%d with_batches=%d "
                "eligible=%d conditional=%d excluded=%d staged=%d",
                source_id, len(drafts), duplicates, with_product, with_batches,
                outcomes["eligible"], outcomes["conditional"], outcomes["excluded"], staged,
            )
            if use_mongo:
                summary["review"] += staged
                publication.source_runs().update_one(
                    {"_id": source_id},
                    {"$set": {"started_at": started, "last_success_at": publication.now(),
                              "last_result": "success", "collected": len(drafts), "staged": staged,
                              "eligible": outcomes["eligible"], "conditional": outcomes["conditional"],
                              "excluded": outcomes["excluded"]}},
                    upsert=True,
                )
        except Exception as exc:
            summary["errors"] += 1
            status = (
                exc.response.status_code
                if not collected and isinstance(exc, HTTPError) and exc.response is not None
                else None
            )
            if status is not None and status in source.get("unavailable_http_statuses", []):
                summary["unavailable"] += 1
                logger.warning("Source %s could not be collected (HTTP %s)", source_id, status)
            elif not collected and isinstance(exc, ConnectTimeout) and source.get("retry_connect_timeout"):
                summary["unavailable"] += 1
                logger.warning("Source %s could not be collected (connection timed out twice)", source_id)
            else:
                logger.exception("Source %s failed", source_id)
            if use_mongo:
                publication.source_runs().update_one(
                    {"_id": source_id},
                    {"$set": {"started_at": started, "last_result": "failed"}},
                    upsert=True,
                )

    logger.info("Ingest finished: %s", summary)
    return summary


def ingest_flow():
    """Prefect entry when installed; otherwise a plain callable."""
    if settings.use_prefect():
        try:
            from prefect import flow

            @flow(name="oncosmart-ingest", log_prints=True)
            def _flow():
                return run_ingest()

            return _flow()
        except Exception as exc:
            logger.warning(
                "Prefect unavailable (%s: %s); running without it",
                type(exc).__name__,
                exc,
            )
    return run_ingest()
