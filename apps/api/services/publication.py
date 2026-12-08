"""Approval, history, and collection status for the public medicine catalogue."""

import hashlib
import json
import os
from datetime import date, datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from apps.api.core import settings
from apps.api.db import mongo
from apps.api.schemas.alerts import Alert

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


def stage_draft(alert):
    candidate = alert.model_dump()
    record_id = alert.record_id
    values = {key: candidate.get(key) for key in COMPARABLE}
    signature = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
    candidate.update(status="pending", source_signature=signature, revision=uuid4().hex)
    candidate.pop("raw_path", None)
    try:
        result = review_records().update_one(
            {"_id": record_id, "source_signature": {"$ne": signature}},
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
        fields.update(published=published, withdrawn=False)
        event["notice"] = published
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
    # Preserve an existing draft so concurrent requests cannot reset edited fields.
    try:
        result = collection.update_one(
            {"_id": record_id, "status": {"$ne": "pending"}},
            {
                "$set": {
                    **notice(record),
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
