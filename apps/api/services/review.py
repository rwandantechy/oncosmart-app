"""Workspace access to the ingest review queue."""

from __future__ import annotations

from pymongo.errors import PyMongoError

from ..core import content
from ..db import mongo
from . import publication, review_mongo
from .review_evidence import with_review_evidence


class NotFound(LookupError):
    """The record is not waiting in the review queue."""


class WriteUnavailable(RuntimeError):
    """The review store cannot accept writes in this environment."""


class ReadUnavailable(RuntimeError):
    """The review store could not load a pending notice."""


def pending(*, include_screened: bool = False) -> dict:
    items = review_mongo.pending(include_screened=include_screened)
    records = [with_review_evidence(item) for item in items]
    if not include_screened:
        records = [
            record for record in records
            if not record["scope_unclear"] and record["oncology_eligibility"] != "excluded"
        ]
    return {"items": records, "total": len(records)}


def pending_item(record_id: str) -> dict:
    try:
        item = review_mongo.pending_item(record_id)
    except (PyMongoError, mongo.NotConfigured) as error:
        raise ReadUnavailable("The pending notice could not be loaded. Try again shortly.") from error
    if item is None:
        raise NotFound(record_id)
    return with_review_evidence(item)


def approve(record_id: str, actor: str = "reviewer") -> dict:
    try:
        ok = publication.change_status(record_id, "approved", actor)
    except (PyMongoError, mongo.NotConfigured) as error:
        raise WriteUnavailable(content.ERRORS["review_write_unavailable"]) from error
    if not ok:
        raise NotFound(record_id)
    return {"record_id": record_id, "status": "approved"}


def reject(record_id: str, actor: str = "reviewer") -> dict:
    try:
        ok = publication.change_status(record_id, "rejected", actor)
    except (PyMongoError, mongo.NotConfigured) as error:
        raise WriteUnavailable(content.ERRORS["review_write_unavailable"]) from error
    if not ok:
        raise NotFound(record_id)
    return {"record_id": record_id, "status": "rejected"}


def update(record_id: str, fields: dict) -> dict:
    try:
        item = review_mongo.update(record_id, fields)
        if item is None:
            raise NotFound(record_id)
        return with_review_evidence(item)
    except (PyMongoError, mongo.NotConfigured) as error:
        raise WriteUnavailable(content.ERRORS["review_write_unavailable"]) from error


def remove(record_id: str) -> dict:
    try:
        ok = review_mongo.remove(record_id)
    except (PyMongoError, mongo.NotConfigured) as error:
        raise WriteUnavailable(content.ERRORS["review_write_unavailable"]) from error
    if not ok:
        raise NotFound(record_id)
    return {"record_id": record_id, "status": "deleted"}
