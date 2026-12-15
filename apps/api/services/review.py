"""Workspace access to the ingest review queue."""

from __future__ import annotations

import logging
import sqlite3

from pymongo.errors import PyMongoError

from src.pipeline.models import DraftAlert
from src.pipeline.review import service as queue

from ..core import content
from . import publication, review_mongo
from .review_evidence import with_review_evidence
from .source_links import with_official_source_url

logger = logging.getLogger(__name__)


class NotFound(LookupError):
    """The record is not waiting in the review queue."""


class WriteUnavailable(RuntimeError):
    """The review store cannot accept writes in this environment."""


class PublicationDisabled(WriteUnavailable):
    """Approval requires live publication to be enabled."""


class ReadUnavailable(RuntimeError):
    """The review store could not load a pending notice."""


def _item(alert: DraftAlert) -> dict:
    payload = alert.as_drug_alert().model_dump()
    payload["status"] = alert.status.value
    payload["validation_errors"] = list(alert.validation_errors)
    payload["extraction_method"] = alert.extraction_method
    payload["affected_product"] = alert.affected_product.model_dump() if alert.affected_product else None
    return with_official_source_url(payload)


def _use_mongo() -> bool:
    return review_mongo.available()


def pending(*, include_screened: bool = False) -> dict:
    if _use_mongo():
        try:
            sqlite_items = [_item(alert) for alert in queue.pending()]
        except Exception:
            logger.warning("SQLite review hydrate skipped", exc_info=True)
            sqlite_items = []
        review_mongo.hydrate_from_sqlite_if_empty(sqlite_items)
        items = review_mongo.pending(include_screened=include_screened)
    else:
        items = [_item(alert) for alert in queue.pending(include_screened=include_screened)]
    records = [with_review_evidence(item) for item in items]
    if not include_screened:
        records = [
            record for record in records
            if not record["scope_unclear"] and record["oncology_eligibility"] != "excluded"
        ]
    return {"items": records, "total": len(records)}


def pending_item(record_id: str) -> dict:
    try:
        if _use_mongo():
            item = review_mongo.pending_item(record_id)
        else:
            item = next((_item(alert) for alert in queue.pending(include_screened=True)
                         if alert.record_id == record_id), None)
    except (PyMongoError, sqlite3.Error) as error:
        raise ReadUnavailable("The pending notice could not be loaded. Try again shortly.") from error
    if item is None:
        raise NotFound(record_id)
    return with_review_evidence(item)


def approve(record_id: str, actor: str = "reviewer") -> dict:
    try:
        if _use_mongo():
            if not publication.enabled():
                raise PublicationDisabled(
                    "Live publication is disabled. An administrator must enable it "
                    "before you can approve this notice."
                )
            ok = publication.change_status(record_id, "approved", actor)
        else:
            ok = queue.approve(record_id)
    except sqlite3.OperationalError as error:
        raise WriteUnavailable(content.ERRORS["review_write_unavailable"]) from error
    if not ok:
        raise NotFound(record_id)
    return {"record_id": record_id, "status": "approved"}


def reject(record_id: str, actor: str = "reviewer") -> dict:
    try:
        if _use_mongo():
            ok = publication.change_status(record_id, "rejected", actor)
        else:
            ok = queue.reject(record_id)
    except sqlite3.OperationalError as error:
        raise WriteUnavailable(content.ERRORS["review_write_unavailable"]) from error
    if not ok:
        raise NotFound(record_id)
    return {"record_id": record_id, "status": "rejected"}


def update(record_id: str, fields: dict) -> dict:
    try:
        if _use_mongo():
            item = review_mongo.update(record_id, fields)
            if item is None:
                raise NotFound(record_id)
            return with_review_evidence(item)
        alert = queue.update(record_id, fields)
        if alert is None:
            raise NotFound(record_id)
        return with_review_evidence(_item(alert))
    except sqlite3.OperationalError as error:
        raise WriteUnavailable(content.ERRORS["review_write_unavailable"]) from error


def remove(record_id: str) -> dict:
    try:
        if _use_mongo():
            ok = review_mongo.remove(record_id)
        else:
            ok = queue.remove(record_id)
    except sqlite3.OperationalError as error:
        raise WriteUnavailable(content.ERRORS["review_write_unavailable"]) from error
    if not ok:
        raise NotFound(record_id)
    return {"record_id": record_id, "status": "deleted"}
