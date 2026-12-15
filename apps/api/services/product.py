"""Storage and evidence rules for the next EveryDoseMatters workflows."""

import base64
import binascii
import hashlib
import hmac
import os
import re
from datetime import timedelta
from uuid import uuid4

from fastapi import HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from ..core.security import signing_secret
from ..db import mongo
from ..schemas import product as schema
from .publication import now

HANDOFFS = {
    "us": ("FDA MedWatch", "https://contact.fda.gov/report-problem"),
    "uk": ("MHRA Yellow Card", "https://www.gov.uk/report-problem-medicine-medical-device"),
    "ca": (
        "Health Canada",
        "https://www.canada.ca/en/health-canada/services/drugs-health-products/compliance-enforcement/problem-reporting/health-product-complaint-process-summary.html",
    ),
    "gh": ("Ghana FDA SafetyWatch", "https://adr.fdaghana.gov.gh/patient.php"),
    "ng": (
        "NAFDAC Med Safety",
        "https://nafdac.gov.ng/nafdac-introduces-improved-med-safety-app-for-reporting-substandard-and-falsified-medical-products/",
    ),
    "rwanda": (
        "Rwanda FDA poor-quality product report",
        "https://monitoring.rwandafda.gov.rw/poor-quality-monitoring/form/",
    ),
}
REGULATOR_DIRECTORY_URL = (
    "https://www.who.int/teams/regulation-prequalification/regulation-and-safety/"
    "regulatory-convergence-networks/certification-scheme/contacts"
)
MARKET_NAMES = {
    "ca": "Canada", "gh": "Ghana", "ng": "Nigeria", "rwanda": "Rwanda",
    "uk": "United Kingdom", "us": "United States",
}
ISO_MARKET_CODES = {"uk": "GB", "rwanda": "RW"}
MARKET_SOURCE_LINKS = {
    "ca": (
        ("Health Canada recalls and safety alerts", "https://recalls-rappels.canada.ca/en"),
        ("Health Canada Drug Product Database", "https://health-products.canada.ca/dpd-bdpp/search"),
    ),
    "rwanda": (
        ("Rwanda FDA recalls", "https://monitoring.rwandafda.gov.rw/recalls/"),
        ("Rwanda medicines register", "https://monitoring.rwandafda.gov.rw/register/hmdr/"),
    ),
    "uk": (
        ("MHRA alerts and recalls", "https://www.gov.uk/drug-device-alerts"),
        ("MHRA medicine product information", "https://products.mhra.gov.uk/"),
    ),
    "us": (
        ("U.S. FDA recall announcements", "https://www.fda.gov/safety/recalls-market-withdrawals-safety-alerts"),
        ("Drugs@FDA approvals database", "https://www.fda.gov/drugsatfda"),
    ),
}
ALIASES = {
    "united states": "us",
    "united states of america": "us",
    "usa": "us",
    "us": "us",
    "united kingdom": "uk",
    "uk": "uk",
    "great britain": "uk",
    "canada": "ca",
    "ghana": "gh",
    "nigeria": "ng",
}
IDENTITY = ("brand", "licence_holder", "manufacturer", "strength", "dosage_form")
PRIVATE_FLAGS = "edm_product_concerns"
REGISTRATIONS = "edm_registrations"
MATCHES = "edm_registration_matches"
PARTNERS = "edm_partner_agreements"
MAX_PHOTO_BYTES = 1024 * 1024


def _normalized(value):
    return re.sub(r"[^\w]+", " ", value.casefold()).strip()


def _market_key(value):
    market = _normalized(value)
    return ALIASES.get(market, market)


def _key(*parts):
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _secret(purpose, value):
    secret = signing_secret()
    return hmac.new(secret.encode(), f"{purpose}:{value}".encode(), hashlib.sha256).hexdigest()


def _public_shape(record):
    return {**{key: value for key, value in record.items() if key != "_id"}, "id": record["_id"]}


def list_records(collection, *, exclude=None, offset=0):
    projection = {field: 0 for field in (exclude or ())}
    cursor = (
        mongo.collection(collection)
        .find({}, projection)
        .sort("updated_at", -1)
        .skip(offset)
        .limit(50)
    )
    return [_public_shape(record) for record in cursor]


def search_registrations(country, query):
    market = _market_key(country)
    query = query.strip()
    if not market or len(query) < 2:
        raise HTTPException(422, "Choose a market and enter a product name or registration number.")
    market_names = {market, *(name for name, key in ALIASES.items() if key == market)}
    patterns = [r"\W+".join(map(re.escape, name.split())) for name in sorted(market_names)]
    cursor = (
        mongo.collection(REGISTRATIONS)
        .find(
            {
                "active": True,
                "country": {"$regex": r"^\s*(?:" + "|".join(patterns) + r")\s*$", "$options": "i"},
                "$or": [
                    {field: {"$regex": re.escape(query), "$options": "i"}}
                    for field in ("brand", "registration_number")
                ],
            },
            {key: 1 for key in (*IDENTITY, "registration_number", "registry_url", "checked_on")},
        )
        .sort([("updated_at", -1), ("_id", 1)])
        .limit(12)
    )
    return [_public_shape(record) for record in cursor]


def _fingerprint(registration):
    return _key(
        *[_normalized(registration.get(field, "")) for field in IDENTITY],
        registration.get("agreement_id") or "",
        registration.get("registry_url") or "",
    )


def alert_version(alert):
    return _key(
        *(
            str(alert.get(field) or "")
            for field in (
                "record_id",
                "source_url",
                "product_name",
                "manufacturer",
                "reason",
                "more_info",
            )
        )
    )


def _usable_agreement(registration, agreements=None):
    agreement_id = registration.get("agreement_id")
    if not agreement_id:
        return True
    if agreements is None:
        agreement = mongo.collection(PARTNERS).find_one({"_id": agreement_id})
    else:
        agreement = agreements.get(agreement_id)
    date = now().date().isoformat()
    return bool(
        agreement
        and agreement["status"] == "active"
        and agreement.get("allow_public_matches", False)
        and agreement.get("signed_on")
        and agreement["signed_on"] <= date
        and (not agreement.get("ends_on") or agreement["ends_on"] >= date)
    )


def save_registration(data: schema.Registration, actor, *, preserve_existing=False):
    if data.checked_on > now().date():
        raise HTTPException(422, "Use a registry check date in the past or today.")
    key = _key(_market_key(data.country), _normalized(data.registration_number))
    fields = {**data.model_dump(mode="json"), "updated_at": now(), "updated_by": actor}
    if data.agreement_id and not mongo.collection(PARTNERS).find_one(
        {"_id": data.agreement_id}, {"_id": 1}
    ):
        raise HTTPException(422, "Select an existing partner agreement.")
    registrations = mongo.collection(REGISTRATIONS)
    if not preserve_existing:
        registrations.update_one({"_id": key}, {"$set": fields}, upsert=True)
        return {"id": key}

    # A notice reviewer can reuse an existing entry without changing its
    # verified details, active status, or partner agreement.
    try:
        inserted = registrations.update_one({"_id": key}, {"$setOnInsert": fields}, upsert=True)
        if inserted.upserted_id is not None:
            return {"id": key}
    except DuplicateKeyError:
        pass  # A concurrent request inserted the registration.
    existing = registrations.find_one({"_id": key})
    if (
        not existing or not existing.get("active")
        or existing.get("registry_url") != fields["registry_url"]
        or any(_normalized(existing.get(field, "")) != _normalized(fields[field]) for field in IDENTITY)
    ):
        raise HTTPException(409, "This registration number already has a different or inactive entry. Check the stored registration before linking it.")
    return {"id": key}


def confirm_match(alert, data: schema.MatchConfirmation, actor):
    registration = mongo.collection(REGISTRATIONS).find_one(
        {"_id": data.registration_id, "active": True}
    )
    if registration is None:
        raise HTTPException(404, "Active registration not found.")
    values = data.model_dump(mode="json")
    if any(_normalized(values[key]) != _normalized(registration.get(key, "")) for key in IDENTITY):
        raise HTTPException(422, "The product details must agree with the registry entry.")
    if any(not _normalized(values[key]) for key in IDENTITY[:3]):
        raise HTTPException(422, "Enter a brand, licence holder and manufacturer.")
    if not _usable_agreement(registration):
        raise HTTPException(422, "The partner agreement must be active and permit public matches.")
    origin = _market_key(alert.get("source_country") or "")
    if not origin:
        raise HTTPException(422, "Record the notice's source jurisdiction before confirming a match.")
    if origin == _market_key(registration["country"]):
        raise HTTPException(422, "Select a registration from another market.")
    record_id = alert["record_id"]
    match_id = _key(record_id, data.registration_id)
    fields = {
        "record_id": record_id,
        "registration_id": data.registration_id,
        "alert_version": alert_version(alert),
        "source_market": origin,
        "registration_version": _fingerprint(registration),
        "evidence_url": str(data.evidence_url),
        "review_notes": data.review_notes,
        "confirmed_by": actor,
        "confirmed_at": now(),
        "active": True,
        "updated_at": now(),
    }
    mongo.collection(MATCHES).update_one({"_id": match_id}, {"$set": fields}, upsert=True)
    return {"id": match_id}


def visible_matches(alert):
    origin = _market_key(alert.get("source_country") or "")
    if not origin:
        return []
    matches = list(
        mongo.collection(MATCHES).find(
            {
                "record_id": alert["record_id"],
                "alert_version": alert_version(alert),
                "active": True,
            }
        )
    )
    if not matches:
        return []
    registrations = {
        row["_id"]: row
        for row in mongo.collection(REGISTRATIONS).find(
            {
                "_id": {"$in": [row["registration_id"] for row in matches]},
                "active": True,
            }
        )
    }
    agreement_ids = list(
        {row["agreement_id"] for row in registrations.values() if row.get("agreement_id")}
    )
    agreements = (
        {
            row["_id"]: row
            for row in mongo.collection(PARTNERS).find({"_id": {"$in": agreement_ids}})
        }
        if agreement_ids
        else {}
    )
    result = []
    for match in matches:
        registration = registrations.get(match["registration_id"])
        if (
            registration
            and origin != _market_key(registration["country"])
            and match.get("source_market", origin) == origin
            and _fingerprint(registration) == match["registration_version"]
            and _usable_agreement(registration, agreements)
        ):
            result.append(
                {
                    **{
                        key: registration[key]
                        for key in (
                            "country",
                            "brand",
                            "licence_holder",
                            "manufacturer",
                            "strength",
                            "dosage_form",
                            "registration_number",
                            "registry_url",
                            "checked_on",
                        )
                        if key in registration
                    },
                    "confirmed_at": match.get("confirmed_at"),
                    "message": (
                        f"Same product registered in {registration['country']}, "
                        "check with your supplier or regulator."
                    ),
                }
            )
    return sorted(result, key=lambda row: row["country"])


def market_resources():
    return {
        "directory_url": REGULATOR_DIRECTORY_URL,
        "markets": [
            {
                "name": name,
                "code": ISO_MARKET_CODES.get(market, market.upper()),
                "links": [
                    {"label": label, "url": url}
                    for label, url in (*MARKET_SOURCE_LINKS.get(market, ()), HANDOFFS[market])
                ],
            }
            for market, name in sorted(MARKET_NAMES.items(), key=lambda item: item[1])
        ],
    }


def handoff(data):
    country = _normalized(data.country)
    destination = HANDOFFS.get(ALIASES.get(country, country))
    fields = [
        ("Product", data.product_name),
        ("Batch", data.batch),
        ("Expiry", data.expiry),
        ("Country", data.country),
        ("Source", data.source),
        ("Concern", data.observation),
    ]
    return {
        "label": destination[0] if destination else "Your national medicines regulator",
        "url": destination[1] if destination else None,
        "directory_url": REGULATOR_DIRECTORY_URL,
        "summary": "\n".join(f"{key}: {value}" for key, value in fields if value),
    }


def _photo(photo):
    try:
        data = base64.b64decode(photo.data, validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(422, "Upload a valid JPG, PNG or WebP image.") from error
    if len(data) > MAX_PHOTO_BYTES:
        raise HTTPException(413, "Each photo must be 1 MB or smaller.")
    signatures = {
        "image/jpeg": data.startswith(b"\xff\xd8\xff"),
        "image/png": data.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/webp": data.startswith(b"RIFF") and data[8:12] == b"WEBP",
    }
    if not signatures[photo.mime_type]:
        raise HTTPException(422, "Upload a valid JPG, PNG or WebP image.")
    return {"mime_type": photo.mime_type, "data": data}


def _rate_limit(address):
    time = now()
    bucket = _secret("flag-rate", f"{address}:{int(time.timestamp()) // 3600}")
    counters = mongo.collection("edm_intake_limits")
    counters.create_index("expire_at", expireAfterSeconds=0)
    result = counters.find_one_and_update(
        {"_id": bucket},
        {"$inc": {"count": 1}, "$setOnInsert": {"expire_at": time + timedelta(hours=2)}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    if result["count"] > 12:
        raise HTTPException(429, "Too many submissions. Try again later.")


def submit_concern(data, address):
    reference = _secret("flag-reference", str(data.request_id))[:32]
    collection = mongo.collection(PRIVATE_FLAGS)
    flag = collection.find_one({"_id": reference}, {"photos": 0, "profile": 0})
    if flag is None:
        photos = [_photo(photo) for photo in data.photos]
        _rate_limit(address)
        time = now()
        fields = data.model_dump(exclude={"request_id", "photos", "product_only_confirmed"})
        flag = {
            "_id": reference,
            **fields,
            "photos": photos,
            "photo_count": len(photos),
            "status": "new",
            "created_at": time,
            "updated_at": time,
        }
        retention_days = int(os.getenv("EDM_CONCERN_RETENTION_DAYS", "0"))
        if retention_days > 0:
            collection.create_index("delete_after", expireAfterSeconds=0)
            flag["delete_after"] = time + timedelta(days=retention_days)
        try:
            collection.insert_one(flag)
        except DuplicateKeyError:
            flag = collection.find_one({"_id": reference}, {"photos": 0, "profile": 0})
            if flag is None:
                raise
    saved = schema.Concern.model_construct(
        **{
            key: flag.get(key, "")
            for key in (
                "country",
                "product_name",
                "batch",
                "expiry",
                "source",
                "observation",
            )
        }
    )
    return {
        "reference": reference,
        "receipt": _secret("flag-receipt", reference),
        "handoff": handoff(saved),
    }


def save_profile(reference, data):
    if not hmac.compare_digest(data.receipt, _secret("flag-receipt", reference)):
        raise HTTPException(404, "Concern reference not found.")
    profiles = mongo.collection(PRIVATE_FLAGS)
    time = now()
    query = {
        "_id": reference,
        "profile": {"$exists": False},
        "created_at": {"$gte": time - timedelta(hours=24)},
    }
    fields = data.model_dump(exclude={"receipt"}, mode="json")
    updated = profiles.update_one(
        query,
        {
            "$set": {"profile": {**fields, "consent_recorded_at": time}, "updated_at": time},
        },
    )
    if not updated.matched_count:
        raise HTTPException(409, "This profile link has expired or has already been used.")
    return {"saved": True}


def save_partner(data, actor, agreement_id=None):
    fields = {**data.model_dump(mode="json"), "updated_at": now(), "updated_by": actor}
    collection = mongo.collection(PARTNERS)
    if agreement_id is None:
        agreement_id = uuid4().hex
        collection.insert_one({"_id": agreement_id, **fields})
    elif not collection.update_one({"_id": agreement_id}, {"$set": fields}).matched_count:
        raise HTTPException(404, "Partner agreement not found.")
    return {"id": agreement_id}
