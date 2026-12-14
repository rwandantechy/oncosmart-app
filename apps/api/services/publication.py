"""Approval, history, and collection status for the public medicine catalogue."""

import hashlib
import json
import os
from datetime import date, datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from apps.api.core import settings
from apps.api.db import mongo, snapshot
from apps.api.schemas.alerts import Alert
from src.scrapers.eligibility import publication_decision

FIELDS = tuple(Alert.model_fields)
COMPARABLE = set(FIELDS) - {"scraped_at"}
EVENT_LIMIT = 100


def enabled():
    return os.getenv("V2_LIVE_PUBLICATION", "").strip().lower() in {"true", "1", "yes", "on"}


def now():
    return datetime.now(timezone.utc)


def review_records():
    return mongo.collection(settings.REVIEW_COLLECTION)


def source_runs():
    return mongo.collection("edm_source_runs")


def notice(record):
    candidate = {key: record.get(key) for key in FIELDS}
    candidate["record_id"] = record.get("record_id") or record["_id"]
    return Alert.model_validate(candidate).model_dump()


def _staged_record_id(collection, candidate):
    record_id = candidate["record_id"]
    product = candidate.get("affected_product") or {}
    source_key = product.get("source_key") or ""
    if candidate["source_id"] != "FDA_US" or not source_key.startswith("D-"):
        return record_id
    # FDA event URLs can cover several affected packs. Once an exact recall
    # number has a stored ID, reuse it even if the displayed name changes.
    existing = collection.find_one(
        {"source_id": "FDA_US", "source_product_key": source_key}, {"_id": 1}
    )
    if existing:
        return existing["_id"]
    legacy = collection.find_one({"_id": record_id}, {"source_product_key": 1, "more_info": 1})
    if legacy and (
        (legacy.get("source_product_key") and legacy["source_product_key"] != source_key)
        or (not legacy.get("source_product_key") and not (legacy.get("more_info") or "").startswith(product["name"]))
    ):
        return hashlib.sha256(f"FDA_US||{source_key}".encode()).hexdigest()
    return record_id


def stage_draft(alert, *, screened=False):
    candidate = alert.model_dump()
    collection = review_records()
    record_id = _staged_record_id(collection, candidate)
    candidate["record_id"] = record_id
    candidate["source_product_key"] = (candidate.get("affected_product") or {}).get("source_key")
    values = {key: candidate.get(key) for key in COMPARABLE | {"affected_product"}}
    signature = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
    status = "screened" if screened else "pending"
    candidate.update(status=status, source_signature=signature, revision=uuid4().hex)
    candidate.pop("raw_path", None)
    query = {"_id": record_id}
    if screened:
        query["status"] = {"$in": ["pending", "screened"]}
        query["$or"] = [{"source_signature": {"$ne": signature}}, {"status": "pending"}]
    else:
        query["$or"] = [{"source_signature": {"$ne": signature}}, {"status": "screened"}]
    try:
        result = collection.update_one(
            query,
            {"$set": candidate},
            upsert=True,
        )
    except DuplicateKeyError:
        # An unchanged draft already exists, or another worker has just staged it.
        return False
    return bool(result.modified_count or result.upserted_id)


def change_status(record_id, status, actor):
    collection = review_records()
    record = collection.find_one({"_id": record_id, "status": "pending"})
    if record is None:
        return False
    fields = {"status": status, "revision": uuid4().hex}
    event = {"action": status, "actor": actor, "at": now()}
    if status == "approved":
        published = notice(record)
        for key in ("product_name", "reason", "source_org", "source_url", "publish_date"):
            if not (published.get(key) or "").strip():
                raise ValueError(f"Add {key.replace('_', ' ')} before publication.")
        if date.fromisoformat(published["publish_date"]).isoformat() != published["publish_date"]:
            raise ValueError("Use a publication date in YYYY-MM-DD format.")
        source = urlsplit(published["source_url"])
        if source.scheme not in {"https", "http"} or not source.hostname:
            raise ValueError("Provide a valid regulator notice URL before publication.")
        decision = publication_decision(record, settings.drugs_catalog_path())
        if decision.status != "eligible":
            raise ValueError(f"Oncology eligibility {decision.status}: {decision.reason}")
        fields.update(published=published, withdrawn=False,
                      published_affected_product=record["affected_product"])
        event["notice"] = published
        event["affected_product"] = record["affected_product"]
        event["eligibility_evidence"] = list(decision.evidence)
    update = collection.update_one(
        {"_id": record_id, "status": "pending", "revision": record.get("revision")},
        {
            "$set": fields,
            "$push": {"history": {"$each": [event], "$slice": -EVENT_LIMIT}},
        },
    )
    return bool(update.modified_count)


def correction(record, actor):
    record_id = record["record_id"]
    collection = review_records()
    stored = collection.find_one({"_id": record_id}, {"published_affected_product": 1})
    # Preserve an existing draft so concurrent requests cannot reset edited fields.
    try:
        result = collection.update_one(
            {"_id": record_id, "status": {"$ne": "pending"}},
            {
                "$set": {
                    **notice(record),
                    "affected_product": (stored or {}).get("published_affected_product"),
                    "status": "pending",
                    "validation_errors": [],
                    "extraction_method": "manual_correction",
                    "revision": uuid4().hex,
                },
                "$push": {
                    "history": {
                        "$each": [{"action": "correction_requested", "actor": actor, "at": now()}],
                        "$slice": -EVENT_LIMIT,
                    }
                },
            },
            upsert=True,
        )
    except DuplicateKeyError:
        return False
    return bool(result.modified_count or result.upserted_id)


def withdraw(record, reason, actor):
    record_id = record["record_id"]
    review_records().update_one(
        {"_id": record_id},
        {
            "$set": {"withdrawn": True, "status": "withdrawn", "revision": uuid4().hex},
            "$setOnInsert": {"record_id": record_id},
            "$push": {
                "history": {
                    "$each": [
                        {
                            "action": "withdrawn",
                            "actor": actor,
                            "at": now(),
                            "reason": reason,
                            "notice": notice(record),
                        }
                    ],
                    "$slice": -EVENT_LIMIT,
                }
            },
        },
        upsert=True,
    )


def overlay(db):
    """Apply reviewed publications without writing to the historical SQLite file."""
    excluded = snapshot.excluded_record_ids(db)
    records = list(
        review_records().find(
            {
                "$or": [
                    {"published": {"$exists": True}},
                    {"withdrawn": True},
                    {"status": "approved"},
                ]
            },
            {**dict.fromkeys(FIELDS, 1), "published": 1, "withdrawn": 1, "status": 1},
        )
    )
    if not records:
        return
    db.execute("CREATE TEMP TABLE alerts AS SELECT * FROM main.alerts")
    db.execute("CREATE UNIQUE INDEX temp.alert_ids ON alerts(record_id)")
    keys = ", ".join((*FIELDS, "snapshot_id"))
    params = ", ".join("?" for _ in range(len(FIELDS) + 1))
    sql = f"INSERT OR REPLACE INTO alerts({keys}) VALUES ({params})"
    for record in records:
        if record["_id"] in excluded:
            continue
        if record.get("withdrawn"):
            db.execute("DELETE FROM alerts WHERE record_id=?", (record["_id"],))
            continue
        published = record.get("published")
        if not published:
            # Older approved records preceded the embedded publication snapshot.
            if not record.get("scraped_at") or not record.get("source_url"):
                continue
            published = notice(record)
        db.execute(sql, [*(published.get(key) for key in FIELDS), "review-published"])
