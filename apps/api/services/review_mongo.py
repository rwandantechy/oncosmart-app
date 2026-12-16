"""MongoDB-backed review queue for writable workspace actions on Vercel."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from pymongo import ReturnDocument

from ..core import settings
from ..db import mongo
from .publication import change_status
from .source_links import with_official_source_url

EDITABLE_FIELDS = frozenset(
    {
        "product_name",
        "reason",
        "more_info",
        "manufacturer",
        "distributor",
        "publish_date",
        "source_country",
        "affected_product",
    }
)


def _collection():
    return mongo.collection(settings.REVIEW_COLLECTION)


def _as_item(doc: dict[str, Any]) -> dict[str, Any]:
    payload = {key: value for key, value in doc.items() if key in EDITABLE_FIELDS | {
        "record_id", "source_id", "source_org", "source_url", "scraped_at",
        "status", "validation_errors", "extraction_method", "raw_path", "source_product_key",
    }}
    payload.setdefault("record_id", doc.get("_id") or doc.get("record_id"))
    payload.setdefault("validation_errors", [])
    payload.setdefault("extraction_method", "existing_scraper")
    payload.setdefault("status", "pending")
    return with_official_source_url(payload)


def pending(*, include_screened=False) -> list[dict[str, Any]]:
    collection = _collection()
    statuses = ["pending", "screened"] if include_screened else ["pending"]
    cursor = collection.find({"status": {"$in": statuses}}).sort("publish_date", -1)
    return [_as_item(doc) for doc in cursor]


def pending_item(record_id: str) -> dict[str, Any] | None:
    doc = _collection().find_one(
        {"_id": record_id, "status": {"$in": ["pending", "screened"]}}
    )
    return _as_item(doc) if doc else None


def update(record_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
    payload = {key: fields[key] for key in EDITABLE_FIELDS if key in fields}
    if not payload:
        return None
    for key, value in list(payload.items()):
        if isinstance(value, str):
            payload[key] = value.strip() or None
    doc = _collection().find_one_and_update(
        {"_id": record_id, "status": "pending"},
        {"$set": {**payload, "revision": uuid4().hex}},
        return_document=ReturnDocument.AFTER,
    )
    return _as_item(doc) if doc else None


def remove(record_id: str) -> bool:
    return change_status(record_id, "discarded", "reviewer")
