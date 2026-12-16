"""Read the public catalogue from MongoDB historical records and review decisions."""

from ..core import settings
from ..schemas.alerts import Alert
from . import mongo

EXCLUSIONS_COLLECTION = "historical_alert_exclusions"
FIELDS = tuple(Alert.model_fields)


def aggregate(*stages, record_id=None):
    """Merge approved versions and withdrawals before applying public filters."""
    fields = {field: 1 for field in FIELDS}
    match_id = [{"$match": {"_id": record_id}}] if record_id is not None else []
    historical = {"$project": {
        **fields, "record_id": "$_id", "priority": {"$literal": 0},
    }}
    legacy_approved = {
        "status": "approved",
        "scraped_at": {"$type": "string", "$ne": ""},
        "source_url": {"$type": "string", "$ne": ""},
    }
    reviewed = [
        *match_id,
        {"$match": {"$or": [
            {"published": {"$type": "object"}}, {"withdrawn": True}, legacy_approved,
        ]}},
        {"$replaceWith": {"$mergeObjects": [
            {field: f"${field}" for field in FIELDS},
            "$published",
            {"_id": "$_id", "record_id": "$_id", "priority": 1, "withdrawn": "$withdrawn"},
        ]}},
    ]
    return mongo.collection(settings.ALERTS_COLLECTION).aggregate([
        *match_id,
        historical,
        {"$unionWith": {"coll": settings.REVIEW_COLLECTION, "pipeline": reviewed}},
        {"$sort": {"priority": -1}},
        {"$group": {"_id": "$_id", "notice": {"$first": "$$ROOT"}}},
        {"$replaceWith": "$notice"},
        {"$match": {"withdrawn": {"$ne": True}}},
        {"$lookup": {
            "from": EXCLUSIONS_COLLECTION, "localField": "_id",
            "foreignField": "_id", "as": "excluded",
        }},
        {"$match": {"excluded.0": {"$exists": False}}},
        {"$project": {**fields, "_id": 0}},
        *stages,
    ])


def records(*, record_id=None, fields=None):
    stages = [{"$sort": {"publish_date": -1, "record_id": 1}}]
    if fields:
        stages.append({"$project": dict.fromkeys(fields, 1)})
    return list(aggregate(*stages, record_id=record_id))
