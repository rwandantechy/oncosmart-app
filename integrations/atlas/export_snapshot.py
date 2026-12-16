"""Seed MongoDB with the preserved historical catalogue."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from pymongo import ASCENDING, DESCENDING, UpdateOne
from pymongo.errors import PyMongoError

from apps.api.core import settings
from apps.api.db import catalogue, mongo

# Fields the API filters and sorts on, so the Atlas copy can serve the same
# queries without a collection scan.
ALERT_INDEXES = (
    ("publish_date", DESCENDING),
    ("source_org", ASCENDING),
    ("source_country", ASCENDING),
    ("product_name", ASCENDING),
    ("snapshot_id", ASCENDING),
)

BATCH_SIZE = 500


class ExportError(RuntimeError):
    """The snapshot is missing, inconsistent, or Atlas rejected the write."""


SEED = Path(__file__).with_name("historical_catalogue.json")


def read_seed(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    snapshot, alerts, exclusions = (payload[key] for key in ("snapshot", "alerts", "exclusions"))
    ids = {row["record_id"] for row in alerts}
    if (len(ids) != len(alerts) or len(alerts) != snapshot["row_count"]
            or ids.intersection(exclusions)
            or any(row["snapshot_id"] != snapshot["version_id"] for row in alerts)):
        raise ExportError("Historical catalogue records do not agree with its metadata.")
    return snapshot, alerts, exclusions


def export_snapshot(database: Path = SEED, dry_run: bool = False, *, if_needed=False) -> dict[str, Any]:
    if if_needed and not dry_run:
        initialized = mongo.collection(settings.SNAPSHOTS_COLLECTION).find_one(
            {"mongo_catalogue_ready": True}, {"_id": 1},
        )
        if initialized:
            return {"snapshot": initialized["_id"], "already_imported": True}
    snapshot, alerts, exclusions = read_seed(database)
    plan = {
        "snapshot": snapshot["version_id"],
        "records": len(alerts),
        "historical_exclusions": len(exclusions),
        "database": settings.auth_database(),
        "alerts_collection": settings.ALERTS_COLLECTION,
        "snapshots_collection": settings.SNAPSHOTS_COLLECTION,
        "dry_run": dry_run,
    }
    if dry_run:
        return plan

    if not mongo.uri():
        raise ExportError("MONGODB_URI is not set, so there is no Atlas to publish to")

    try:
        collection = mongo.collection(settings.ALERTS_COLLECTION)
        snapshots = mongo.collection(settings.SNAPSHOTS_COLLECTION)

        for field, direction in ALERT_INDEXES:
            collection.create_index([(field, direction)])

        written = 0
        for start in range(0, len(alerts), BATCH_SIZE):
            batch = alerts[start : start + BATCH_SIZE]
            result = collection.bulk_write(
                [
                    UpdateOne(
                        {"_id": row["record_id"]},
                        {"$set": {key: value for key, value in row.items() if key != "record_id"}},
                        upsert=True,
                    )
                    for row in batch
                ],
                ordered=False,
            )
            written += result.upserted_count + result.matched_count

        if exclusions:
            mongo.collection(catalogue.EXCLUSIONS_COLLECTION).bulk_write(
                [UpdateOne({"_id": record_id}, {"$set": {"historical": True}}, upsert=True)
                 for record_id in exclusions],
                ordered=False,
            )
        stored = collection.count_documents({"_id": {"$in": [row["record_id"] for row in alerts]}})
        if stored != len(alerts):
            raise ExportError(f"Atlas holds {stored} of the {len(alerts)} historical notices")
        snapshots.update_one({"_id": snapshot["version_id"]}, {"$set": {
            **{key: value for key, value in snapshot.items() if key != "version_id"},
            "mongo_catalogue_ready": True,
        }}, upsert=True)
    except PyMongoError as error:
        raise ExportError(f"Atlas write failed: {error}") from error

    return plan | {"written": written, "stored": stored}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=Path, default=SEED)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--if-needed", action="store_true")
    args = parser.parse_args()
    for key, value in export_snapshot(args.seed, args.dry_run, if_needed=args.if_needed).items():
        print(f"{key}: {value}")


if __name__ == "__main__":
    main()
